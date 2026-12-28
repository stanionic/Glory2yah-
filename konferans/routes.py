import re
from flask import Blueprint, render_template, request, jsonify, session, send_from_directory, current_app, url_for, redirect
from flask_socketio import emit, join_room, leave_room
from flask_login import login_required, current_user
from app import db, limiter
from app.models import (
    KonferansRoom, KonferansRecording, KonferansStreamSession,
    KonferansPlatformConnection, User,
)
from app.utils.security import admin_required
from app.services.gkach_service import GkachService
from app.utils.validators import ValidationError
import hashlib
import uuid
import os
import json
import random
import string
import urllib.parse
from werkzeug.security import generate_password_hash, check_password_hash, safe_join
from werkzeug.utils import secure_filename
from sqlalchemy import or_
from datetime import datetime, timedelta, timezone
import secrets

# Server-side RTMP live-relay gateway (owner browser -> ffmpeg -> platform ingest)
from konferans import stream_relay
# Optional Facebook auto-Live (Graph API): creates the broadcast + reads the key.
from konferans import facebook_live
# Monthly subscription (500 Gkach/mwa) that replaced the 250 Gkach/lè top-up.
from konferans import subscription as konf_sub

_ALLOWED_RECORDING_EXTS = {'.webm', '.mp4', '.mkv', '.mov', '.ogg', '.m4v'}
_MAX_RECORDING_MB = 512

# ===== Social-media live streaming (Facebook / YouTube / TikTok / custom RTMP) =====
_STREAM_PLATFORMS = {
    'facebook': {
        'label': 'Facebook Live',
        'ingest_hint': 'rtmps://live-api-s.facebook.com:443/rtmp/',
        'dashboard': 'https://www.facebook.com/live/producer',
        'help': 'Konekte paj ou a yon sèl fwa epi KONFERANS ap kreye Live la pou ou. Oubyen, al sou Facebook Live Producer, kreye yon "Live video" ak "Streaming software", epi kopye Server URL la + Stream Key la.',
    },
    'youtube': {
        'label': 'YouTube Live',
        'ingest_hint': 'rtmp://a.rtmp.youtube.com/live2',
        'dashboard': 'https://studio.youtube.com/channel/livestreaming',
        'help': 'Nan YouTube Studio → Go Live → "Streaming software", kopye Stream URL la + Stream Key la.',
    },
    'tiktok': {
        'label': 'TikTok Live',
        'ingest_hint': 'rtmp://push.tiktokcdn.com/live',
        'dashboard': 'https://livecenter.tiktok.com/producer',
        'help': 'Nan TikTok Live Center → "Go LIVE" (atè 18 ans + / kont ki gen aksè Live), kopye Server URL la + Stream Key la.',
    },
    'whatsapp': {
        'label': 'WhatsApp (Sove Konferans)',
        'ingest_hint': '',
        'dashboard': None,
        'help': 'Anrejistre odio konferans lan epi pataje l nan WhatsApp (gade lyen telechajman an apre anrejistreman).',
    },
    'custom': {
        'label': 'RTMP Custom',
        'ingest_hint': 'rtmp://',
        'dashboard': None,
        'help': 'Antre URL RTMP(S) pwòp ou (MediaMTX, nginx-rtmp, Twitch, konfere…).',
    },
}

# Runtime state of the active live session per room (survives reconnects of
# other participants; owner re-join reads status via /api/stream/status).
# room_id: {platform, title, ingest_url, stream_key_masked, started_at: datetime, session_db_id}
#
# MULTI-WORKER: production runs gunicorn with 4 workers, so a plain dict would
# give each worker its own view of who is live (a participant polling
# /api/stream/status could hit a worker that says "not live"). Redis is the
# shared source of truth; the dict stays as a local fallback when Redis is down.
room_stream_sessions = {}

_STREAM_SESSION_TTL = 12 * 3600  # > Facebook's 8h broadcast ceiling


def _redis_client():
    """The app-wide Redis client, or None when Redis is unavailable."""
    try:
        from app import redis_client
        return redis_client
    except Exception:
        return None


def _stream_session_key(room_id):
    return f'konferans:stream_session:{room_id}'


def _decode_session(raw):
    """Parse a session payload coming back from Redis (started_at -> datetime)."""
    if not raw:
        return None
    data = json.loads(raw)
    started = data.get('started_at')
    data['started_at'] = datetime.fromisoformat(started) if started else None
    return data


def _session_get(room_id):
    """Shared live-session state for a room, or None when nothing is live."""
    if not room_id:
        return None
    r = _redis_client()
    if r is not None:
        try:
            return _decode_session(r.get(_stream_session_key(room_id)))
        except Exception as e:
            print(f"Redis session read failed for {room_id}: {e}")
    return room_stream_sessions.get(room_id)


def _session_set(room_id, data):
    """Publish the live-session state so every worker sees the same thing."""
    room_stream_sessions[room_id] = data
    r = _redis_client()
    if r is not None:
        try:
            payload = dict(data)
            started = payload.get('started_at')
            payload['started_at'] = started.isoformat() if started else None
            r.setex(_stream_session_key(room_id), _STREAM_SESSION_TTL, json.dumps(payload))
        except Exception as e:
            print(f"Redis session write failed for {room_id}: {e}")


def _session_pop(room_id):
    """Read-and-clear the session state (used when a live stops)."""
    local = room_stream_sessions.pop(room_id, None)
    r = _redis_client()
    if r is not None:
        try:
            raw = r.get(_stream_session_key(room_id))
            r.delete(_stream_session_key(room_id))
            shared = _decode_session(raw)
            return local or shared
        except Exception as e:
            print(f"Redis session pop failed for {room_id}: {e}")
    return local


def _mask_stream_key(key):
    """Mask a stream key — we only ever persist/display a masked version."""
    if not key:
        return None
    k = str(key).strip()
    if len(k) <= 4:
        return '****'
    return '*' * (len(k) - 4) + k[-4:]


def _stream_session_payload(room_id):
    """Snapshot of the current live-stream state for a room (or None)."""
    s = _session_get(room_id)
    if not s:
        return None
    started_at = s.get('started_at')
    elapsed = None
    if started_at:
        try:
            elapsed = max(0, int((datetime.utcnow() - started_at).total_seconds()))
        except Exception:
            elapsed = None
    return {
        'room_id': room_id,
        'platform': s.get('platform'),
        'platform_label': (_STREAM_PLATFORMS.get(s.get('platform'), {}) or {}).get('label', s.get('platform')),
        'title': s.get('title'),
        'stream_key_masked': s.get('stream_key_masked'),
        'started_at': started_at.isoformat() if started_at else None,
        'elapsed_seconds': elapsed,
        'session_id': s.get('session_db_id'),
        'relay': bool(s.get('relay')),
        'relay_pending': bool(s.get('relay_pending')),
        'relay_error': s.get('relay_error'),
    }


def _so_emit_stream(event, payload, room_id):
    """Broadcast a streaming event to everyone in the Socket.IO room.

    Uses the app-level SocketIO instance (HTTP routes have no socket request
    context, so flask_socketio.emit() would fail with a namespace error).
    """
    try:
        from app import socketio as _socketio
        _socketio.emit(event, payload, room=room_id, namespace='/')
    except Exception as e:
        print(f"Error broadcasting stream event '{event}': {e}")


# --------------------------------------------------------------------------- #
# Facebook auto-Live (optional) — OAuth state + stored Page connection
# --------------------------------------------------------------------------- #
_FB_STATE_SALT = 'konferans-facebook-oauth'
_FB_STATE_MAX_AGE = 15 * 60  # seconds


def _fb_serializer():
    """Signed-state serializer (itsdangerous ships with Flask)."""
    from itsdangerous import URLSafeTimedSerializer
    secret = current_app.config.get('SECRET_KEY')
    if not secret:
        # Never fall back to a hard-coded signing key: OAuth state would be
        # forgeable by anyone who knows the source code.
        raise RuntimeError('SECRET_KEY is required to sign Facebook OAuth state')
    return URLSafeTimedSerializer(secret, salt=_FB_STATE_SALT)


def _fb_make_state(room_id, user_id=None):
    """State binds the room AND the user who started the OAuth round-trip."""
    if user_id is None:
        try:
            user_id = current_user.id if current_user.is_authenticated else None
        except Exception:
            user_id = None
    return _fb_serializer().dumps({'room_id': room_id, 'user_id': user_id})


def _fb_read_state(state):
    """Return the signed state payload (dict) when valid and fresh, else None."""
    from itsdangerous import BadSignature, SignatureExpired
    try:
        data = _fb_serializer().loads(state, max_age=_FB_STATE_MAX_AGE)
        return data if isinstance(data, dict) else None
    except (SignatureExpired, BadSignature):
        return None
    except Exception:
        return None


def _fb_redirect_uri():
    """The OAuth callback URL registered in the Meta App dashboard."""
    return url_for('konferans.facebook_callback', _external=True)


def _fb_get_connection(user_id, platform='facebook'):
    """Newest active platform connection of a user (or None)."""
    if not user_id:
        return None
    try:
        return KonferansPlatformConnection.query.filter_by(
            user_id=user_id, platform=platform, is_active=True
        ).order_by(KonferansPlatformConnection.id.desc()).first()
    except Exception:
        return None


def _fb_save_connection(user_id, page):
    """Store/refresh the encrypted Page access token. Returns the row or None."""
    token_enc = facebook_live.encrypt_token(page.get('access_token'))
    if not token_enc:
        return None
    conn = _fb_get_connection(user_id)
    if not conn:
        conn = KonferansPlatformConnection(user_id=user_id, platform='facebook')
        db.session.add(conn)
    conn.account_id = str(page.get('id') or '')
    conn.account_name = (page.get('name') or '')[:255]
    conn.token_enc = token_enc
    conn.scopes = facebook_live.FACEBOOK_SCOPES
    conn.is_active = True
    db.session.commit()
    return conn


def _stop_stream_session(room_id, reason='manual'):
    """Stop the active live session of a room (shared by HTTP stop + disconnect).

    Single source of truth so the in-RAM state, the DB row and the room
    broadcast can never drift apart — otherwise a ghost "LIVE" banner stays on
    every participant screen after the owner closes the tab.

    Returns the 'streaming_stopped' payload, or None when nothing was live.
    """
    active = _session_pop(room_id)
    if not active:
        return None

    # Always tear down the ffmpeg publisher (if any) so the RTMP ingest
    # connection is closed the instant the session stops for any reason.
    try:
        stream_relay.stop_broadcaster(room_id)
    except Exception as e:
        print(f"Error stopping broadcaster for {room_id}: {e}")

    # Close a broadcast that was created through the Facebook Graph API, so the
    # Facebook side does not stay "live" on a dead feed. Best-effort only.
    fb_live_id = active.get('facebook_live_id')
    if fb_live_id:
        try:
            conn = _fb_get_connection(active.get('facebook_user_id'))
            token = facebook_live.decrypt_token(conn.token_enc) if conn else None
            if token:
                facebook_live.end_live_video(fb_live_id, token)
        except Exception as e:
            print(f"Error ending Facebook live {fb_live_id}: {e}")

    now = datetime.utcnow()
    try:
        duration = max(0, int((now - active.get('started_at')).total_seconds()))
    except Exception:
        duration = None

    try:
        session_db_id = active.get('session_db_id')
        row = db.session.get(KonferansStreamSession, session_db_id) if session_db_id else None
        if row:
            row.status = 'stopped'
            row.stopped_at = now
            row.duration_seconds = duration
            db.session.commit()
    except Exception:
        db.session.rollback()

    payload = {
        'room_id': room_id,
        'platform': active.get('platform'),
        'title': active.get('title'),
        'duration_seconds': duration,
        'stopped_reason': reason,
    }
    _so_emit_stream('streaming_stopped', payload, room_id)
    return payload


def _fb_end_live_best_effort(fb_live_id, token):
    """End a Facebook broadcast created during a start attempt that failed afterwards."""
    if not fb_live_id or not token:
        return
    try:
        facebook_live.end_live_video(fb_live_id, token)
    except Exception as e:
        print(f"Error ending Facebook live {fb_live_id}: {e}")


FREE_MINUTES_DEFAULT = 45
# DEPRECATED pricing: the room no longer bills 250 Gkach/lè. Kept only so
# legacy rows (konferans_rooms.gkach_per_hour) and old invoices still render.
GKACH_PER_HOUR_DEFAULT = 250
REMINDER_INTERVAL_MIN = 10
# Current model: after the free window the owner needs a monthly subscription.
KONFERANS_MONTHLY_PRICE = konf_sub.MONTHLY_PRICE_GKACH  # 500 Gkach / mwa
BILLING_HEARTBEAT_SEC = 60  # owner tab reports elapsed time this often

# Participant-download grants (recording master lives on the owner's device).
DOWNLOAD_GRANT_TTL_SEC = 10 * 60   # single-use, 10 minutes to complete
DOWNLOAD_CHUNK_BYTES = 256 * 1024  # advisory size for the device->device relay

konferans_bp = Blueprint('konferans', __name__, url_prefix='/konferans', template_folder='templates')

# Global variables for room management
active_rooms = {}  # room_id: {participants: [], is_recording: False, ...}
room_participants = {}  # room_id: {socket_id: user_name}
room_whiteboard = {}  # room_id: {strokes: [], current_color: '#000000', current_size: 2}
room_polls = {}  # room_id: {poll_id: {question, options, votes, active}}
room_raised_hands = {}  # room_id: [user_name, ...]
room_breakouts = {}  # room_id: {breakout_rooms: [{id, name, participants: []}]}
room_socket_users = {}  # room_id: {socket_id: {user_name, user_id, is_owner}}
room_waiting = {}  # room_id: [{sid: str, user_name: str, ts: datetime}]
room_banned = {}  # room_id: set[str] of banned user_names
room_admitted = {}  # room_id: set[str] of user_names already admitted via the waiting room


def _broadcast_locks(room_id, room=None):
    """Build & emit current mic/cam/chat/class + waiting room state for a room."""
    from flask_socketio import emit as _so_emit
    locks = {
        'mic_locked': False,
        'cam_locked': False,
        'chat_locked': False,
        'class_locked': False,
        'waiting_room': bool(active_rooms.get(room_id, {}).get('waiting_room')),
        'room_locked': bool(active_rooms.get(room_id, {}).get('room_locked')),
    }
    try:
        if room is None:
            room = KonferansRoom.query.filter_by(room_id=room_id, is_active=True).first()
        if room:
            locks['mic_locked'] = bool(getattr(room, 'mic_locked', False))
            locks['cam_locked'] = bool(getattr(room, 'cam_locked', False))
            locks['chat_locked'] = bool(getattr(room, 'chat_locked', False))
            locks['class_locked'] = bool(getattr(room, 'class_locked', False))
    except Exception:
        pass
    _so_emit('room_locks_updated', locks, room=room_id)
    return locks


def _broadcast_participants(room_id):
    """Re-emit the full participants list with sid + ownership info (for UI moderation menus)."""
    from flask_socketio import emit as _so_emit
    info = []
    for sid, name in room_participants.get(room_id, {}).items():
        ident = room_socket_users.get(room_id, {}).get(sid, {})
        info.append({
            'sid': sid,
            'user_name': name,
            'is_owner': bool(ident.get('is_owner')),
            'user_id': ident.get('user_id'),
        })
    _so_emit('participants_info', {'list': info}, room=room_id)


def _broadcast_waiting(room_id):
    from flask_socketio import emit as _so_emit
    waiting = room_waiting.get(room_id, [])
    clean = []
    for w in waiting:
        ts = w.get('ts')
        try:
            ts_iso = ts.isoformat() if ts else None
        except Exception:
            ts_iso = None
        clean.append({
            'sid': w.get('sid'),
            'user_name': w.get('user_name'),
            'ts': ts_iso,
        })
    _so_emit('waiting_list_updated', {'count': len(clean), 'list': clean}, room=room_id)


def _socket_member(room_id, sid):
    """Return the authenticated socket identity only if it joined this room."""
    return room_socket_users.get(room_id, {}).get(sid)


def _socket_owner(room_id, sid):
    identity = _socket_member(room_id, sid)
    return bool(identity and identity.get('is_owner'))


def _identity_member_key(user_name, user_id=None):
    """Stable moderation key for a socket participant.

    Authenticated accounts are keyed by user id, so renaming in the lobby or
    reconnecting cannot bypass a ban, and another guest cannot borrow an
    admitted display name. Guests (no account) fall back to their name.
    """
    if user_id is not None:
        try:
            return f'uid:{int(user_id)}'
        except (TypeError, ValueError):
            pass
    return 'name:' + str(user_name or '').strip()[:80]


def _room_owner(room):
    return bool(
        room and current_user.is_authenticated and room.user_id
        and int(room.user_id) == int(current_user.id)
    )


def _room_access_mode(room):
    """Return a valid access mode, including unmigrated legacy rows."""
    mode = getattr(room, 'access_mode', None)
    if mode in ('open', 'code'):
        return mode
    return 'code' if getattr(room, 'password', None) else 'open'


def _room_requires_code(room):
    """Whether entry needs the separate access code (fails closed if missing)."""
    return _room_access_mode(room) == 'code'


def _room_schedule_state(room, now=None):
    """Return the persisted room lifecycle using UTC-naive timestamps."""
    now = now or datetime.utcnow()
    if getattr(room, 'ended_at', None):
        return 'ended'
    if getattr(room, 'started_at', None):
        return 'live'
    scheduled_at = getattr(room, 'scheduled_at', None)
    if scheduled_at:
        return 'scheduled' if scheduled_at > now else 'ready'
    return 'live'


def _room_is_scheduled(room, now=None):
    return _room_schedule_state(room, now) == 'scheduled'


def _open_scheduled_room_if_due(room, now=None):
    """Open a due room once and keep billing anchored to its scheduled time."""
    if getattr(room, 'started_at', None) or not getattr(room, 'scheduled_at', None):
        return _room_schedule_state(room, now)
    now = now or datetime.utcnow()
    if now >= room.scheduled_at:
        room.started_at = room.scheduled_at
        db.session.commit()
    return _room_schedule_state(room, now)


def _parse_scheduled_at(value):
    """Parse ISO-8601 input and normalize it to UTC-naive for the model."""
    if value in (None, ''):
        return None
    if not isinstance(value, str):
        raise ValueError('invalid scheduled_at')
    parsed = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _scheduled_at_iso(room):
    scheduled_at = getattr(room, 'scheduled_at', None)
    return scheduled_at.isoformat() + 'Z' if scheduled_at else None


def _ensure_room_runtime(room_id):
    """Initialize the in-process runtime state shared by live room handlers."""
    state = active_rooms.setdefault(room_id, {
        'participants': [],
        'is_recording': False,
        'recording_started_by': None,
    })
    state.setdefault('billing', {
        'gkach_charged_total': 0,
        'last_reminder_minutes': 0,
        'free_minutes': FREE_MINUTES_DEFAULT,
        'gkach_per_hour': GKACH_PER_HOUR_DEFAULT,
        'credit_bought_minutes': 0,
        'last_charge_minute': FREE_MINUTES_DEFAULT,
    })
    return state


def _room_owner_user(room):
    """The User row of the room's owner (socket handlers may run for anyone)."""
    try:
        if room and room.user_id:
            return User.query.filter_by(id=int(room.user_id)).first()
    except Exception:
        return None
    return None


def _billing_gate(room):
    """Server-authoritative billing decision for a room.

    The room is free for `free_minutes` (45) from started_at. Past that window
    the owner must hold an entitled monthly subscription (500 Gkach/mwa).

    Evaluated on the SERVER, not in the owner's browser: the countdown in
    room.html is only a UI hint, and a client-side-only gate would let an
    owner keep a room running indefinitely by ignoring the modal.

    Rooms that already bought time under the retired 250 Gkach/lè model keep
    it: credit_bought_minutes still covers the room until it runs out.
    """
    free_min = int(getattr(room, 'free_minutes', 0) or FREE_MINUTES_DEFAULT)
    started = getattr(room, 'started_at', None)
    now = datetime.utcnow()
    elapsed_min = int((now - started).total_seconds() // 60) if started else 0

    sub = {'status': 'EXPIRED', 'entitled': False, 'days_remaining': 0,
           'expiration': None, 'monthly_price': KONFERANS_MONTHLY_PRICE}
    try:
        owner_user = _room_owner_user(room)
        if owner_user is not None:
            sub = konf_sub.state_for_user(owner_user)
    except Exception:
        pass

    legacy_credit = int(getattr(room, 'credit_bought_minutes', 0) or 0)
    past_free = elapsed_min >= free_min
    # Strictly MORE legacy credit than the overage already consumed: once the
    # bought minutes are exactly used up the room locks, no free grace minute.
    covered_by_legacy = legacy_credit > (elapsed_min - free_min)
    entitled = (not past_free) or bool(sub.get('entitled')) or covered_by_legacy

    return {
        'entitled': bool(entitled),
        'locked': not entitled,
        'elapsed_minutes': elapsed_min,
        'free_minutes': free_min,
        'past_free_window': past_free,
        'subscription_status': sub.get('status'),
        'days_remaining': sub.get('days_remaining', 0),
        'expiration': sub.get('expiration'),
        'monthly_price': sub.get('monthly_price', KONFERANS_MONTHLY_PRICE),
    }


def _safe_billing_gate(room):
    """_billing_gate() that never breaks page rendering.

    Fails CLOSED: if the gate itself raises we must not hand an entitled room to
    someone we could not verify. The owner can still subscribe/renew to unlock.
    """
    try:
        return _billing_gate(room)
    except Exception:
        return {
            'entitled': False, 'locked': True, 'elapsed_minutes': 0,
            'free_minutes': FREE_MINUTES_DEFAULT, 'past_free_window': False,
            'subscription_status': 'UNKNOWN', 'days_remaining': 0,
            'expiration': None, 'monthly_price': KONFERANS_MONTHLY_PRICE,
        }


def _broadcast_billing(room_id, room=None):
    """Push the authoritative billing state to the room and lock it if needed."""
    from app import socketio as _sio

    def _so_emit(event, data, room=None):      # works with or without a request context
        _sio.emit(event, data, room=room)
    try:
        if room is None:
            room = KonferansRoom.query.filter_by(room_id=room_id, is_active=True).first()
        if not room:
            return None
        gate = _billing_gate(room)
    except Exception as e:
        print(f"[konferans/billing] gate check failed for {room_id}: {e}")
        return None

    state = active_rooms.setdefault(room_id, {'participants': [], 'is_recording': False})
    was_locked = bool(state.get('billing_locked'))
    state['billing_locked'] = gate['locked']
    state['billing'] = state.get('billing') or {}
    state['billing']['free_minutes'] = gate['free_minutes']
    state['billing']['last_check_minute'] = gate['elapsed_minutes']

    _so_emit('billing_state', gate, room=room_id)

    # A room that just fell out of entitlement gets locked for everyone but the
    # owner, who is told exactly what to do (subscribe) to bring it back.
    if gate['locked'] and not was_locked:
        _so_emit('billing_locked', {
            'message': ('Tan gratis la fini epi abònman KONFERANS lan pa aktif. '
                        f'Abonnen pou {gate["monthly_price"]} Gkach pa mwa pou kontinye '
                        'san limit.'),
            'monthly_price': gate['monthly_price'],
        }, room=room_id)
        try:
            _stop_room_media_for_billing(room_id, room)
        except Exception as e:
            print(f"[konferans/billing] media stop failed for {room_id}: {e}")
    elif not gate['locked'] and was_locked:
        _so_emit('billing_unlocked', {'message': 'Abònman aktif! Ou ka rekòmanse konferans lan.'}, room=room_id)
    return gate


def _stop_room_media_for_billing(room_id, room):
    """Locking a room must actually end the conference, not just grey out buttons.

    The owner's browser is the only media source (see startLiveRelay), so the
    lock event plus this server-side teardown stops the RTMP relay through the
    single existing stop path and clears the recording flag; the client tears
    its MediaRecorder down when it receives 'billing_locked'.
    """
    try:
        _stop_stream_session(room_id, reason='billing')
    except Exception as e:
        print(f"[konferans/billing] relay stop error: {e}")
    if room_id in active_rooms:
        active_rooms[room_id]['is_recording'] = False
        active_rooms[room_id]['recording_started_by'] = None


def _billing_locked_for(room_id):
    """Authoritative check used by recording / live-stream gates: recomputed from the DB
    on every call (a cached flag only changes when a browser pings, so it can be stale)."""
    try:
        room = KonferansRoom.query.filter_by(room_id=room_id, is_active=True).first()
        if room is not None:
            gate = _billing_gate(room)
            active_rooms.setdefault(room_id, {'participants': [], 'is_recording': False})
            active_rooms[room_id]['billing_locked'] = gate['locked']
            return bool(gate['locked'])
    except Exception:
        pass
    # Fallback on the last known state when the DB check itself failed.
    try:
        return bool(active_rooms.get(room_id, {}).get('billing_locked'))
    except Exception:
        return False


def enforce_billing_once():
    """Server-side sweep: lock every running room whose free window is over and whose owner
    has no active plan (stops relay + recording, notifies the room). Independent of browsers.
    Returns the number of rooms currently locked."""
    locked = 0
    for room_id in list(active_rooms.keys()):
        try:
            gate = _broadcast_billing(room_id)
            if gate and gate['locked']:
                locked += 1
        except Exception as e:
            print(f"[konferans/billing] sweep failed for {room_id}: {e}")
    return locked


_billing_watcher_started = False


def start_billing_watcher(app, interval=None):
    """Start ONE background sweep (default every 60 s). Disabled under TESTING or interval<=0."""
    global _billing_watcher_started
    interval = int(interval if interval is not None
                   else app.config.get('KONFERANS_BILLING_WATCH_SECONDS', 60) or 0)
    if _billing_watcher_started or interval <= 0 or app.config.get('TESTING'):
        return False
    from app import socketio as _sio

    def _loop():
        while True:
            _sio.sleep(interval)
            try:
                with app.app_context():
                    enforce_billing_once()
            except Exception as e:                # never let the watcher die
                print(f"[konferans/billing] watcher error: {e}")
    _sio.start_background_task(_loop)
    _billing_watcher_started = True
    return True


# =====================================================================
# PARTICIPANT DOWNLOAD OF A KONFERANS (owner-authorized, device-to-device)
#
# The recording master copy lives on the room owner's device, so the server
# cannot serve the bytes. It acts as the notary instead: it records who asked,
# asks the owner, mints a single-use grant, and relays the owner's chunks only
# to that one participant. Nothing is written to disk here.
# =====================================================================
download_grants = {}  # token: {room_id, participant_sid, recording_id, ...}
dl_requests = {}      # req_id: {room_id, participant_sid, recording_id, status}

_DL_GRANT_REDIS_PREFIX = 'konferans:dl_grant:'


def _dl_grant_redis_set(token, data, ttl):
    r = _redis_client()
    if r is None:
        return
    try:
        r.setex(_DL_GRANT_REDIS_PREFIX + token, ttl, json.dumps(data, default=str))
    except Exception as e:
        print(f"[konferans/dl] redis grant write failed: {e}")


def _dl_grant_redis_get(token):
    r = _redis_client()
    if r is None:
        return None
    try:
        raw = r.get(_DL_GRANT_REDIS_PREFIX + token)
        return json.loads(raw) if raw else None
    except Exception:
        return None


def _dl_grant_redis_del(token):
    r = _redis_client()
    if r is None:
        return
    try:
        r.delete(_DL_GRANT_REDIS_PREFIX + token)
    except Exception:
        pass


def _grant_store(token, grant):
    """Keep the grant local AND shared: the participant's socket usually lives
    on a different gunicorn worker than the owner's."""
    download_grants[token] = grant
    _dl_grant_redis_set(token, grant, DOWNLOAD_GRANT_TTL_SEC)


def _grant_lookup(token):
    grant = download_grants.get(token)
    if grant is None:
        grant = _dl_grant_redis_get(token)
        if grant:
            download_grants[token] = grant
    if not grant:
        return None
    try:
        if datetime.fromisoformat(grant.get('expires_at')) < datetime.utcnow():
            _grant_revoke(token)
            return None
    except Exception:
        pass
    return grant


def _grant_revoke(token):
    download_grants.pop(token, None)
    _dl_grant_redis_del(token)


def _owner_sid(room_id):
    """The socket id of the owner currently connected to a room (or None)."""
    for sid, ident in room_socket_users.get(room_id, {}).items():
        if ident.get('is_owner'):
            return sid
    return None


def _find_recording(room_id, recording_id=None, filename=None):
    """One recording of a room: newest when neither id nor filename is given."""
    try:
        query = KonferansRecording.active().filter_by(room_id=room_id)
        if recording_id:
            return query.filter_by(id=int(recording_id)).first()
        if filename:
            return query.filter_by(filename=secure_filename(str(filename))).first()
        return query.order_by(KonferansRecording.id.desc()).first()
    except Exception:
        return None


def _notify_owner_of_download_request(room, participant_name, recording, req_id):
    """Best-effort owner alert: in-app/push via NotificationHub + WhatsApp."""
    try:
        from app.services.notification_hub import NotificationHub
        NotificationHub.create(
            recipient_id=room.user_id,
            notification_type='konferans_download_request',
            recipient_whatsapp=getattr(room, 'creator_whatsapp', None),
            title='Demann telechajman KONFERANS',
            message=(f'{participant_name} vle telechaje Konferans '
                     f'"{getattr(recording, "title", None) or recording.filename}". '
                     'Apwouve nan sal la.'),
            category='konferans',
            data={'room_id': room.room_id, 'req_id': req_id,
                  'recording_id': recording.id},
        )
    except Exception as e:
        print(f"[konferans/dl] in-app notify failed: {e}")
    try:
        from app.services.notification_service import _send_whatsapp_alert
        import threading
        phone = getattr(room, 'creator_whatsapp', None)
        if phone:
            threading.Thread(
                target=_send_whatsapp_alert,
                args=(f'[KONFERANS] {participant_name} mande telechaje konferans '
                      f'"{getattr(recording, "title", None) or recording.filename}". '
                      f'Louvri sal la {getattr(room, "room_code", "")} pou apwouve/reyte.',
                      phone),
                daemon=True,
            ).start()
    except Exception as e:
        print(f"[konferans/dl] whatsapp notify failed: {e}")

def register_socketio_handlers(socketio, app=None):
    """Register all socketio event handlers"""
    if app is not None:
        start_billing_watcher(app)
    
    @socketio.on('join')
    def handle_join(data):
        """Handle user joining a room — checks ban list, waiting room state, locks."""
        from flask_socketio import join_room, emit
        data = data if isinstance(data, dict) else {}
        room_id = data.get('room_id')
        user_name = data.get('user_name')
        if not isinstance(room_id, str) or not isinstance(user_name, str):
            return
        # Client-supplied values are relayed to every peer: trim and cap them.
        room_id = room_id.strip()[:128]
        user_name = ''.join(ch for ch in user_name if ch.isprintable()).strip()[:80]
        if not room_id or not user_name:
            return

        join_uid = None
        try:
            if current_user.is_authenticated and getattr(current_user, 'id', None) is not None:
                join_uid = int(current_user.id)
        except Exception:
            join_uid = None
        join_key = _identity_member_key(user_name, join_uid)

        # Get room from database to check max participants
        room = KonferansRoom.query.filter_by(room_id=room_id, is_active=True).first()
        if not room:
            emit('join_error', {'message': 'Sal sa pa egziste oubyen li pa aktif.'}, room=request.sid)
            return

        if _room_is_scheduled(room):
            emit('join_error', {
                'message': 'Sal la poko louvri. Li pwograme pou yon dat apre.',
                'scheduled_at': _scheduled_at_iso(room),
                'schedule_status': 'scheduled',
            }, room=request.sid)
            return

        # --- BAN LIST CHECK (account id first, display name for guests) ---
        banned = room_banned.get(room_id, set())
        if join_key in banned or (f'name:{user_name}' in banned and join_uid is None):
            emit('join_error', {
                'message': 'Ou te retire de sal la. Kontakte pwopriyetè a si ou vle antre.'
            }, room=request.sid)
            return

        # --- OWNER STATUS ---
        is_owner_call = _room_owner(room)

        # --- ROOM LOCKED / WAITING ROOM CHECK (owner + admin always bypass) ---
        is_super_admin = False
        try:
            if current_user.is_authenticated and bool(getattr(current_user, 'is_admin', False)):
                is_super_admin = True
        except Exception:
            is_super_admin = False
        can_bypass = is_owner_call or is_super_admin

        # --- ACCESS-CODE GATE (owner + admin bypass; flag set by /room) ---
        if _room_requires_code(room) and not can_bypass:
            if not session.get(f'konf_pw_ok_{room.room_id}'):
                emit('join_error', {
                    'message': 'Sal sa pwoteje ak yon kòd aksè. Tanpri antre atravè paj sal la.'
                }, room=request.sid)
                return

        _open_scheduled_room_if_due(room)

        use_waiting = bool(active_rooms.get(room_id, {}).get('waiting_room'))
        room_locked = bool(active_rooms.get(room_id, {}).get('room_locked'))

        # --- BILLING GATE (server-authoritative) ---
        # Past the free window, an owner without the monthly plan cannot keep
        # the conference running, and no new participant may enter it. The
        # owner (and admins) still get in so they can reach the pay screen.
        gate = None
        try:
            gate = _billing_gate(room)
            active_rooms.setdefault(room_id, {'participants': [], 'is_recording': False})
            active_rooms[room_id]['billing_locked'] = gate['locked']
        except Exception:
            gate = None
        if gate and gate['locked'] and not can_bypass:
            emit('join_error', {
                'message': ('Sal la pa disponib kounye a: peryòd gratis la fini epi '
                            'abònman pwopriyetè a pa aktif.')
            }, room=request.sid)
            return

        # Users already admitted once skip re-queueing (the admission_granted
        # handler reloads the page, which re-emits 'join'). Keyed on the
        # account id for signed-in users so a name cannot be borrowed.
        already_admitted = join_key in room_admitted.get(room_id, set())

        if not can_bypass:
            if room_locked and use_waiting and not already_admitted:
                # Do NOT join the SocketIO room — keep the waiting list in RAM
                room_waiting.setdefault(room_id, [])
                # Avoid duplicates for same sid
                room_waiting[room_id] = [w for w in room_waiting[room_id] if w.get('sid') != request.sid]
                room_waiting[room_id].append({
                    'sid': request.sid,
                    'user_name': user_name,
                    'identity_key': join_key,
                    'user_id': join_uid,
                    'ts': datetime.now(),
                })
                emit('admission_required', {
                    'message': 'Nap tann pwomotè a otorize ou antre nan sal la...',
                    'room_name': getattr(room, 'room_name', '')
                }, room=request.sid)
                _broadcast_waiting(room_id)
                return

            if room_locked and not use_waiting:
                count_now = len(active_rooms.get(room_id, {}).get('participants', []))
                if count_now >= 1:
                    emit('join_error', {
                        'message': 'Sal la fèmen kounye a. Tanpri kontakte pwopriyetè a.'
                    }, room=request.sid)
                    return

        # Enforce max_participants ceiling BEFORE allowing join
        try:
            max_p = int(getattr(room, 'max_participants', 50) or 50)
        except (TypeError, ValueError):
            max_p = 50
        current_count = len(active_rooms.get(room_id, {}).get('participants', []))
        if current_count >= max_p and not can_bypass:
            emit('join_error', {
                'message': 'Sal la deja koupli (max {} patisipan). Tanpri eseye ankò pita oubyen kontakte pwopriyetè a.'.format(max_p)
            }, room=request.sid)
            return

        from flask_socketio import join_room as _jr2, emit as _e2
        _jr2(room_id)

        # Add participant to room
        if room_id not in active_rooms:
            active_rooms[room_id] = {
                'participants': [],
                'is_recording': False,
                'recording_started_by': None,
                'is_screen_sharing': False,
                'screen_sharer': None,
                'waiting_room': False,
                'room_locked': False,
            }

        if user_name not in active_rooms[room_id]['participants']:
            active_rooms[room_id]['participants'].append(user_name)

        room_participants[room_id] = room_participants.get(room_id, {})
        room_participants[room_id][request.sid] = user_name
        room_socket_users[room_id] = room_socket_users.get(room_id, {})
        room_socket_users[room_id][request.sid] = {
            'user_name': user_name,
            'user_id': join_uid,
            'is_owner': _room_owner(room),
        }

        # Get list of other participants
        peers = []
        for sid, name in room_participants[room_id].items():
            if sid != request.sid:
                peers.append({'sid': sid, 'user_name': name})

        # Send existing peers + room locks + current waiting count to the new user
        emit('all_users', peers, room=request.sid)
        locks_now = {
            'mic_locked': bool(getattr(room, 'mic_locked', False)),
            'cam_locked': bool(getattr(room, 'cam_locked', False)),
            'chat_locked': bool(getattr(room, 'chat_locked', False)),
            'class_locked': bool(getattr(room, 'class_locked', False)),
            'waiting_room': bool(active_rooms[room_id].get('waiting_room')),
            'room_locked': bool(active_rooms[room_id].get('room_locked')),
        }
        emit('room_locks_updated', locks_now, room=request.sid)

        # The owner's tab drives the billing UI: hand it the server's verdict
        # (and the room-wide download permission) immediately on join/reload.
        if is_owner_call and gate:
            emit('billing_state', gate, room=request.sid)
            emit('download_policy', {
                'allow_download': bool(getattr(room, 'allow_download', False)),
            }, room=request.sid)

        # Send current whiteboard state to new user
        if room_id in room_whiteboard and room_whiteboard[room_id].get('strokes'):
            emit('whiteboard_state', {
                'strokes': room_whiteboard[room_id]['strokes']
            }, room=request.sid)

        # Notify others in room
        emit('user_joined', {
            'sid': request.sid,
            'user_name': user_name,
            'participants': active_rooms[room_id]['participants']
        }, room=room_id, skip_sid=request.sid)

        # Re-broadcast enriched participant info + waiting list (for owner UI refresh)
        _broadcast_participants(room_id)
        if is_owner_call or is_super_admin:
            _broadcast_waiting(room_id)

    @socketio.on('billing_ping')
    def handle_billing_ping(data):
        """Owner-tab heartbeat: the server decides whether the room may run.

        The browser countdown only renders the UI; this is what actually locks
        a room once the 45 free minutes are gone and no plan is active.
        """
        from flask_socketio import emit
        room_id = (data or {}).get('room_id')
        if not room_id or not _socket_owner(room_id, request.sid):
            return
        gate = _broadcast_billing(room_id)
        if gate is None:
            return
        emit('billing_state', gate, room=request.sid)

    # ---------------- participant download of a KONFERANS ----------------
    @socketio.on('dl_request')
    def handle_dl_request(data):
        """A participant asks for the room's recording.

        Two gates must both be open before the owner is even bothered: the
        room-wide allow_download toggle, and the owner's explicit approval of
        THIS request. Until then no byte moves.
        """
        from flask_socketio import emit
        data = data or {}
        room_id = data.get('room_id')
        identity = _socket_member(room_id, request.sid)
        if not room_id or not identity:
            return

        room = KonferansRoom.query.filter_by(room_id=room_id, is_active=True).first()
        if not room:
            emit('dl_error', {'message': 'Sal la pa egziste oubyen li pa aktif.'}, room=request.sid)
            return

        if not bool(getattr(room, 'allow_download', False)):
            emit('dl_error', {
                'message': 'Pwopriyetè sal la pa pèmèt telechajman pou sal sa a.',
                'reason': 'not_allowed',
            }, room=request.sid)
            return

        # Locked class mode: participants cannot download either.
        if getattr(room, 'class_locked', False) and not _socket_owner(room_id, request.sid):
            emit('dl_error', {
                'message': 'Mòd Klas aktif: telechajman fèmen pou patisipan yo.',
                'reason': 'class_locked',
            }, room=request.sid)
            return

        rec = _find_recording(room_id, data.get('recording_id'), data.get('filename'))
        if rec is None:
            emit('dl_error', {
                'message': 'Pa gen anrejistreman pou sal sa a.',
                'reason': 'no_recording',
            }, room=request.sid)
            return

        owner_sid = _owner_sid(room_id)
        if not owner_sid:
            emit('dl_error', {
                'message': ("Pwopriyetè a pa konekte kounye a. Li dwe ouvè sal la "
                            "pou l ka voye Konferans lan bay ou."),
                'reason': 'owner_offline',
            }, room=request.sid)
            return

        req_id = secrets.token_urlsafe(16)
        dl_requests[req_id] = {
            'req_id': req_id,
            'room_id': room_id,
            'participant_sid': request.sid,
            'participant_name': identity.get('user_name') or 'Patisipan',
            'recording_id': rec.id,
            'filename': rec.filename,
            'title': getattr(rec, 'title', None),
            'file_size': int(rec.file_size or 0) or None,
            'device_source': bool(getattr(rec, 'stored_on_owner_device', False)),
            'status': 'pending',
            'requested_at': datetime.utcnow().isoformat(),
        }
        _notify_owner_of_download_request(room, dl_requests[req_id]['participant_name'],
                                          rec, req_id)
        emit('dl_request_received', dl_requests[req_id], room=owner_sid)
        emit('dl_request_pending', {
            'req_id': req_id,
            'message': 'Demann ou an ale bay pwopriyetè a. Nap tann apwobasyon li…',
        }, room=request.sid)

    @socketio.on('dl_approve')
    def handle_dl_approve(data):
        """Owner approves a pending request → mint a single-use, 10-minute grant."""
        from flask_socketio import emit
        data = data or {}
        req_id = (data.get('req_id') or '').strip()
        req = dl_requests.get(req_id)
        if not req or req.get('status') != 'pending':
            emit('dl_error', {'message': 'Demann sa a pa valab ankò.'}, room=request.sid)
            return
        if not _socket_owner(req['room_id'], request.sid):
            emit('dl_error', {'message': 'Se sèl pwopriyetè sal la ki ka apwouve.'}, room=request.sid)
            return

        token = secrets.token_urlsafe(24)
        grant = {
            'token': token,
            'req_id': req_id,
            'room_id': req['room_id'],
            'participant_sid': req['participant_sid'],
            'recording_id': req['recording_id'],
            'filename': req['filename'],
            'title': req.get('title'),
            'total_bytes': req.get('file_size'),
            'bytes_relayed': 0,
            'chunks_relayed': 0,
            'max_chunks': int(_MAX_RECORDING_MB * 1024 * 1024 / DOWNLOAD_CHUNK_BYTES) + 64,
            'created_at': datetime.utcnow().isoformat(),
            'expires_at': (datetime.utcnow() + timedelta(seconds=DOWNLOAD_GRANT_TTL_SEC)).isoformat(),
            'chunk_size': DOWNLOAD_CHUNK_BYTES,
        }
        _grant_store(token, grant)
        req['status'] = 'approved'

        emit('dl_granted', {
            'token': token,
            'filename': req['filename'],
            'title': req.get('title'),
            'total_bytes': req.get('file_size'),
            'chunk_size': DOWNLOAD_CHUNK_BYTES,
            'expires_in': DOWNLOAD_GRANT_TTL_SEC,
            'message': 'Pwopriyetè a apwouve! Telechajman ap kòmanse…',
        }, room=req['participant_sid'])
        emit('dl_request_resolved', {'req_id': req_id, 'status': 'approved'}, room=request.sid)
        # The owner's device is the only copy, so the owner tab is the one that
        # has to push the bytes — it needs the token and the file name back.
        emit('dl_grant_owner', {
            'token': token,
            'req_id': req_id,
            'room_id': req['room_id'],
            'filename': req['filename'],
            'device_source': req.get('device_source', True),
            'total_bytes': req.get('file_size'),
            'chunk_size': DOWNLOAD_CHUNK_BYTES,
            'expires_in': DOWNLOAD_GRANT_TTL_SEC,
            'participant_name': req.get('participant_name'),
        }, room=request.sid)

    @socketio.on('dl_deny')
    def handle_dl_deny(data):
        """Owner refuses: the participant is told, nothing else happens."""
        from flask_socketio import emit
        data = data or {}
        req_id = (data.get('req_id') or '').strip()
        req = dl_requests.get(req_id)
        if not req or not _socket_owner(req['room_id'], request.sid):
            return
        req['status'] = 'denied'
        emit('dl_denied', {
            'message': 'Pwopriyetè a refize demann telechajman sa a.',
        }, room=req['participant_sid'])
        emit('dl_request_resolved', {'req_id': req_id, 'status': 'denied'}, room=request.sid)

    @socketio.on('dl_chunk')
    def handle_dl_chunk(data):
        """Relay one recording chunk from the owner's device to one participant.

        The bytes only pass through this process — they are never written to the
        server disk, which is what keeps the master copy on the owner's device.
        """
        from flask_socketio import emit
        data = data or {}
        token = (data.get('token') or '').strip()
        room_id = data.get('room_id')
        if not token or not room_id or not _socket_owner(room_id, request.sid):
            return
        grant = _grant_lookup(token)
        if not grant:
            emit('dl_error', {'message': 'Otorizasyon telechajman an pa valab ankò.'},
                 room=request.sid)
            return
        if grant.get('room_id') != room_id:
            emit('dl_error', {'message': 'Otorizasyon telechajman an pa valab pou sal sa a.'},
                 room=request.sid)
            return

        payload = data.get('data')
        if not isinstance(payload, (bytes, bytearray)):
            return
        try:
            seq = int(data.get('seq') or 0)
        except (TypeError, ValueError):
            return
        if seq < 0 or grant['chunks_relayed'] >= grant['max_chunks']:
            _grant_revoke(token)
            emit('dl_error', {'message': 'Transfè a depase limit.'}, room=grant['participant_sid'])
            return

        grant['bytes_relayed'] = int(grant['bytes_relayed']) + len(payload)
        grant['chunks_relayed'] = int(grant['chunks_relayed']) + 1
        if grant.get('total_bytes') and grant['bytes_relayed'] > int(grant['total_bytes']) * 1.1:
            _grant_revoke(token)
            emit('dl_error', {'message': 'Transfè a depase gwosè anrejistreman an.'},
                 room=grant['participant_sid'])
            return
        download_grants[token] = grant
        _dl_grant_redis_set(token, grant, DOWNLOAD_GRANT_TTL_SEC)

        emit('dl_chunk', {
            'token': token,
            'seq': seq,
            'total': data.get('total'),
            'filename': grant['filename'],
            'last': bool(data.get('last')),
            'data': bytes(payload),
        }, room=grant['participant_sid'])

    @socketio.on('dl_complete')
    def handle_dl_complete(data):
        """Owner finished pushing: burn the grant so it cannot be replayed."""
        from flask_socketio import emit
        data = data or {}
        token = (data.get('token') or '').strip()
        grant = _grant_lookup(token)
        if not grant or not _socket_owner(grant.get('room_id'), request.sid):
            return
        participant_sid = grant['participant_sid']
        _grant_revoke(token)
        dl_requests.pop(grant.get('req_id'), None)
        emit('dl_complete', {
            'token': token,
            'filename': grant['filename'],
            'bytes': grant['bytes_relayed'],
        }, room=participant_sid)
        emit('dl_transfer_done', {'filename': grant['filename']}, room=request.sid)

    @socketio.on('dl_cancel')
    def handle_dl_cancel(data):
        """Either side aborts; a cancelled grant can never be reused."""
        from flask_socketio import emit
        data = data or {}
        token = (data.get('token') or '').strip()
        grant = _grant_lookup(token)
        if not grant:
            return
        is_owner = _socket_owner(grant.get('room_id'), request.sid)
        is_participant = grant.get('participant_sid') == request.sid
        if not is_owner and not is_participant:
            return

        # Never trust a client-supplied "by" role: only the granted participant
        # or the authenticated owner socket may revoke this transfer.
        requester = 'owner' if is_owner else 'participant'
        _grant_revoke(token)
        emit('dl_cancelled', {
            'message': 'Telechajman an anile.',
            'by': requester,
        }, room=(grant['participant_sid'] if is_owner else request.sid))

    @socketio.on('sending_signal')
    def handle_sending_signal(data):
        """Relay WebRTC signaling only between members of the same room."""
        from flask_socketio import emit
        data = data or {}
        room_id = data.get('room_id')
        user_to_signal = data.get('user_to_signal')
        signal = data.get('signal')

        sender = _socket_member(room_id, request.sid)
        recipient = _socket_member(room_id, user_to_signal)
        if not room_id or not signal or not sender or not recipient or user_to_signal == request.sid:
            return

        emit('user_joined_signal', {
            'signal': signal,
            'caller_id': request.sid,
            'user_name': sender.get('user_name', 'Unknown'),
        }, room=user_to_signal)

    @socketio.on('chat_message')
    def handle_chat_message(data):
        """Handle chat messages"""
        from flask_socketio import emit
        room_id = data.get('room_id')
        message = data.get('message', '').strip()
        identity = _socket_member(room_id, request.sid)
        user_name = identity.get('user_name') if identity else None

        if not room_id or not message or not user_name:
            return

        if len(message) > 500:  # Limit message length
            return

        # Enforce the owner's chat lock server-side (owner exempt)
        if not identity.get('is_owner'):
            chat_locked = False
            try:
                room_row = KonferansRoom.query.filter_by(room_id=room_id, is_active=True).first()
                chat_locked = bool(getattr(room_row, 'chat_locked', False)) if room_row else False
            except Exception:
                chat_locked = False
            if chat_locked:
                emit('chat_rejected', {
                    'message': 'Chat la fèmen pa pwomotè a.'
                }, room=request.sid)
                return

        # Broadcast message to room
        emit('chat_message', {
            'user_name': user_name,
            'message': message,
            'timestamp': datetime.now().strftime('%H:%M')
        }, room=room_id)

    @socketio.on('start_recording')
    def handle_start_recording(data):
        """Handle recording start"""
        from flask_socketio import emit
        room_id = data.get('room_id')

        if not room_id or room_id not in active_rooms or not _socket_owner(room_id, request.sid):
            return

        # A locked room must not keep producing new media either.
        if _billing_locked_for(room_id):
            emit('billing_locked', {
                'message': 'Sal la fèmen paske tan gratis la fini. Abonnen pou ou ka anrejistre.'
            }, room=request.sid)
            return

        active_rooms[room_id]['is_recording'] = True
        active_rooms[room_id]['recording_started_by'] = room_participants.get(room_id, {}).get(request.sid)

        emit('recording_started', room=room_id)

    @socketio.on('stop_recording')
    def handle_stop_recording(data):
        """Handle recording stop"""
        from flask_socketio import emit
        room_id = data.get('room_id')

        if not room_id or room_id not in active_rooms or not _socket_owner(room_id, request.sid):
            return

        active_rooms[room_id]['is_recording'] = False
        active_rooms[room_id]['recording_started_by'] = None

        emit('recording_stopped', room=room_id)

    @socketio.on('stream_start')
    def handle_stream_start(data):
        """Owner starts the REAL RTMP relay from the socket that will carry the media.

        /api/stream/start only records the session; ffmpeg has to be spawned by
        the worker owning THIS socket connection, because the MediaRecorder
        chunks that feed it arrive on this same connection. With gunicorn
        running several workers, spawning it from the HTTP request would create
        the process in a worker that never receives a single chunk.
        """
        data = data or {}
        room_id = data.get('room_id')
        ingest_url = (data.get('ingest_url') or '').strip()
        stream_key = (data.get('stream_key') or '').strip()
        if not room_id or not _socket_owner(room_id, request.sid):
            return
        # Past the free window with no active plan the room may not start a new
        # broadcast: that would keep feeding ffmpeg for free.
        if _billing_locked_for(room_id):
            emit('billing_locked', {
                'message': 'Sal la fèmen paske tan gratis la fini. Abonnen pou 500 Gkach pa mwa anvan ou rekòmanse.'
            }, room=request.sid)
            return
        session = _session_get(room_id)
        if not session:
            return
        if not ingest_url or not stream_key:
            emit('stream_relay_error', {
                'room_id': room_id,
                'error': 'Server URL ak Stream Key obligatwa pou difizyon reyèl la.',
            }, room=room_id)
            return
        try:
            ok, err, info = stream_relay.start_broadcaster(room_id, ingest_url, stream_key)
        except Exception as e:
            ok, err, info = False, f'Relay error: {e}', None
        session['relay'] = bool(ok)
        session['relay_pending'] = not ok
        session['relay_error'] = None if ok else err
        _session_set(room_id, session)
        if ok:
            emit('stream_relay_started', {
                'room_id': room_id,
                'relay': True,
                'ffmpeg': (info or {}).get('ffmpeg'),
            }, room=room_id)
        else:
            emit('stream_relay_error', {
                'room_id': room_id,
                'error': err or 'Difizyon reyèl la pa demare.',
            }, room=room_id)

    @socketio.on('stream_stop')
    def handle_stream_stop(data):
        """Owner stops the live: tear down the ffmpeg publisher in THIS worker.

        The session state and the room broadcast are handled by
        /api/stream/stop, which may land on a DIFFERENT gunicorn worker. So we
        only kill the local ffmpeg process here (idempotent) and never touch the
        shared session store — otherwise the HTTP stop would find nothing and
        wrongly answer 404.
        """
        data = data or {}
        room_id = data.get('room_id')
        if not room_id or not _socket_owner(room_id, request.sid):
            return
        try:
            stream_relay.stop_broadcaster(room_id)
        except Exception as e:
            print(f"Error stopping broadcaster via socket for {room_id}: {e}")

    @socketio.on('stream_chunk')
    def handle_stream_chunk(chunk, meta=None):
        """Receive a WebM chunk from the owner's browser and feed the ffmpeg publisher.

        Emitted as socket.emit('stream_chunk', arrayBuffer, {room_id}). Only the
        room owner may push media, and only while a real relay is active.
        """
        meta = meta or {}
        room_id = meta.get('room_id') if isinstance(meta, dict) else None
        if not room_id:
            return
        session = _session_get(room_id)
        if not session:
            # The session was stopped from another worker (or never started) —
            # drop any ffmpeg process this worker may still be holding.
            stream_relay.stop_broadcaster(room_id)
            return
        if not session.get('relay'):
            return
        if not _socket_owner(room_id, request.sid):
            return
        ok = stream_relay.feed_chunk(room_id, chunk)
        if not ok:
            # Publisher died (bad key / network / platform rejected) — tell the room.
            session['relay'] = False
            session['relay_error'] = 'Relay entèwonp — difizyon reyèl la kanpe.'
            _session_set(room_id, session)
            emit('stream_relay_error', {
                'room_id': room_id,
                'error': 'Relay entèwonp — videyo a pa rive sou platfòm nan.',
            }, room=room_id)

    @socketio.on('start_screen_share')
    def handle_start_screen_share(data):
        """Handle screen sharing start"""
        from flask_socketio import emit
        room_id = data.get('room_id')

        if not room_id or room_id not in active_rooms or not _socket_member(room_id, request.sid):
            return

        active_rooms[room_id]['is_screen_sharing'] = True
        active_rooms[room_id]['screen_sharer'] = room_participants.get(room_id, {}).get(request.sid)

        emit('screen_share_started', {
            'sharer': active_rooms[room_id]['screen_sharer']
        }, room=room_id)

    @socketio.on('stop_screen_share')
    def handle_stop_screen_share(data):
        """Handle screen sharing stop"""
        from flask_socketio import emit
        room_id = data.get('room_id')

        if not room_id or room_id not in active_rooms or not _socket_member(room_id, request.sid):
            return

        active_rooms[room_id]['is_screen_sharing'] = False
        active_rooms[room_id]['screen_sharer'] = None

        emit('screen_share_stopped', room=room_id)

    @socketio.on('share_media')
    def handle_share_media(data):
        """Handle media sharing — broadcast to room for display in main window or chat"""
        from flask_socketio import emit
        room_id = data.get('room_id')
        identity = _socket_member(room_id, request.sid)
        user_name = identity.get('user_name') if identity else None
        # Whitelist every client-supplied field before relaying it to the whole
        # room (stored/reflected XSS + javascript: URLs came straight through).
        media_url = data.get('media_url')
        media_type = str(data.get('media_type', 'image') or 'image').lower()
        display_mode = data.get('display_mode', 'main')  # 'main' or 'chat'
        original_name = data.get('original_name', '') or ''

        if not room_id or not media_url or not user_name:
            return
        if not isinstance(media_url, str):
            return
        media_url = media_url.strip()
        # Uploaded media only: same-origin path under /static/uploads/konferans/.
        if (not media_url.startswith('/static/uploads/konferans/')
                or '..' in media_url or '\\' in media_url or '//' in media_url):
            return
        if media_type not in ('image', 'video', 'audio', 'document', 'file'):
            media_type = 'document'
        if display_mode not in ('main', 'chat'):
            display_mode = 'main'
        original_name = os.path.basename(str(original_name).replace('\\', '/'))[:200]

        # Locked class: no screen sharing / media forwarding by participants.
        try:
            _room_row = KonferansRoom.query.filter_by(room_id=room_id, is_active=True).first()
            if (_room_row is not None and getattr(_room_row, 'class_locked', False)
                    and not _socket_owner(room_id, request.sid)):
                return
        except Exception:
            pass

        # Broadcast media to room (including sender for confirmation)
        emit('media_shared', {
            'user_name': user_name,
            'url': media_url,
            'media_url': media_url,
            'media_type': media_type,
            'display_mode': display_mode,
            'original_name': original_name,
            'timestamp': datetime.now().strftime('%H:%M')
        }, room=room_id)

    @socketio.on('screen_offer')
    def handle_screen_offer(data):
        """Handle screen sharing offer"""
        from flask_socketio import emit
        room_id = data.get('room_id')
        offer = data.get('offer')

        if not room_id or not offer or not _socket_member(room_id, request.sid):
            return

        emit('screen_offer', {
            'offer': offer,
            'from': room_participants.get(room_id, {}).get(request.sid)
        }, room=room_id, skip_sid=request.sid)

    @socketio.on('screen_answer')
    def handle_screen_answer(data):
        """Handle screen sharing answer"""
        from flask_socketio import emit
        room_id = data.get('room_id')
        answer = data.get('answer')

        if not room_id or not answer or not _socket_member(room_id, request.sid):
            return

        emit('screen_answer', {
            'answer': answer,
            'from': room_participants.get(room_id, {}).get(request.sid)
        }, room=room_id, skip_sid=request.sid)

    @socketio.on('screen_ice_candidate')
    def handle_screen_ice_candidate(data):
        """Handle screen sharing ICE candidate"""
        from flask_socketio import emit
        room_id = data.get('room_id')
        candidate = data.get('candidate')

        if not room_id or not candidate or not _socket_member(room_id, request.sid):
            return

        emit('screen_ice_candidate', {
            'candidate': candidate,
            'from': room_participants.get(room_id, {}).get(request.sid)
        }, room=room_id, skip_sid=request.sid)

    @socketio.on('room_name_updated')
    def handle_room_name_updated(data):
        """Handle room name update — persist to DB ONLY when requester is owner, then broadcast"""
        from flask_socketio import emit
        room_id = data.get('room_id')
        room_name = (data.get('room_name') or '').strip()

        if not room_id or not room_name or not _socket_owner(room_id, request.sid):
            return

        # Persist only when the owned room still exists and is active.
        room = KonferansRoom.query.filter_by(room_id=room_id, is_active=True).first()
        if not room:
            return
        try:
            if len(room_name) > 120:
                room_name = room_name[:120]
            room.room_name = room_name
            db.session.commit()
        except Exception:
            db.session.rollback()
            return

        # Broadcast the persisted name to all participants in the room.
        emit('room_name_changed', {
            'room_id': room_id,
            'room_name': room_name
        }, room=room_id)

    # ===== WHITEBOARD EVENTS =====
    @socketio.on('whiteboard_draw')
    def handle_whiteboard_draw(data):
        """Handle whiteboard drawing"""
        from flask_socketio import emit
        room_id = data.get('room_id')
        stroke = data.get('stroke')

        if not room_id or not stroke or not _socket_member(room_id, request.sid):
            return

        if room_id not in room_whiteboard:
            room_whiteboard[room_id] = {'strokes': [], 'current_color': '#000000', 'current_size': 2}

        room_whiteboard[room_id]['strokes'].append(stroke)

        emit('whiteboard_draw', {
            'stroke': stroke,
            'user_name': room_participants.get(room_id, {}).get(request.sid, 'Unknown')
        }, room=room_id, skip_sid=request.sid)

    @socketio.on('whiteboard_clear')
    def handle_whiteboard_clear(data):
        """Handle whiteboard clear"""
        from flask_socketio import emit
        room_id = data.get('room_id')

        if not room_id or not _socket_owner(room_id, request.sid):
            return

        if room_id in room_whiteboard:
            room_whiteboard[room_id]['strokes'] = []

        emit('whiteboard_cleared', room=room_id)

    @socketio.on('whiteboard_undo')
    def handle_whiteboard_undo(data):
        """Handle whiteboard undo"""
        from flask_socketio import emit
        room_id = data.get('room_id')

        if (not room_id or room_id not in room_whiteboard
                or not _socket_owner(room_id, request.sid)):
            return

        if room_whiteboard[room_id]['strokes']:
            room_whiteboard[room_id]['strokes'].pop()

        emit('whiteboard_undone', room=room_id)

    # ===== MEDIA ANNOTATION EVENTS (Selection Pen / Highlighter for teacher-uploaded media) =====
    @socketio.on('media_annotation')
    def handle_media_annotation(data):
        """Broadcast a pen/highlight/rect/arrow annotation drawn on shared media (owner-only write)."""
        from flask_socketio import emit
        room_id = data.get('room_id')
        stroke = data.get('stroke')
        user_name = data.get('user_name') or room_participants.get(room_id, {}).get(request.sid, 'Unknown')

        if not room_id or not stroke:
            return
        # Only owner socket identity may originate new annotation strokes (broadcast rest to room)
        if not _socket_owner(room_id, request.sid):
            return

        emit('media_annotation', {
            'stroke': stroke,
            'user_name': user_name,
        }, room=room_id)

    @socketio.on('media_annotation_undo')
    def handle_media_annotation_undo(data):
        """Owner requested undo — broadcast a pop instruction to all clients."""
        from flask_socketio import emit
        room_id = data.get('room_id')
        if not room_id or not _socket_owner(room_id, request.sid):
            return
        emit('media_annotation_undo', {
            'removed_ts': data.get('removed_ts'),
        }, room=room_id)

    @socketio.on('media_annotation_clear')
    def handle_media_annotation_clear(data):
        """Owner requested erase-all — broadcast clear to all clients."""
        from flask_socketio import emit
        room_id = data.get('room_id')
        if not room_id or not _socket_owner(room_id, request.sid):
            return
        emit('media_annotation_clear', room=room_id)

    @socketio.on('media_annotation_remove')
    def handle_media_annotation_remove(data):
        """Owner erased one stroke with the eraser tool — drop it everywhere."""
        from flask_socketio import emit
        room_id = data.get('room_id')
        sid = data.get('sid')
        if not room_id or not sid or not _socket_owner(room_id, request.sid):
            return
        emit('media_annotation_remove', {
            'sid': sid,
            'user_name': data.get('user_name') or room_participants.get(room_id, {}).get(request.sid, 'Unknown'),
        }, room=room_id)

    @socketio.on('media_view')
    def handle_media_view(data):
        """Owner zoomed / scrolled the shared media — relay the viewport (zoom +
        scroll fraction) so participants follow the live edition."""
        from flask_socketio import emit
        room_id = data.get('room_id')
        if not room_id or not _socket_owner(room_id, request.sid):
            return
        try:
            zoom = int(data.get('zoom') or 0)
        except (TypeError, ValueError):
            zoom = 0

        def _frac(key):
            try:
                val = float(data.get(key) or 0)
            except (TypeError, ValueError):
                val = 0.0
            return round(min(1.0, max(0.0, val)), 4)

        emit('media_view', {
            'zoom': max(0, min(400, zoom)),
            'fx': _frac('fx'),
            'fy': _frac('fy'),
            'user_name': data.get('user_name') or room_participants.get(room_id, {}).get(request.sid, 'Unknown'),
        }, room=room_id, skip_sid=request.sid)

    # ===== POLL EVENTS =====
    @socketio.on('poll_create')
    def handle_poll_create(data):
        """Handle poll creation"""
        from flask_socketio import emit
        room_id = data.get('room_id')
        question = data.get('question')
        options = data.get('options')

        if (not room_id or not question or not options or len(options) < 2
                or not _socket_owner(room_id, request.sid)):
            return

        if room_id not in room_polls:
            room_polls[room_id] = {}

        poll_id = str(uuid.uuid4())[:8]
        room_polls[room_id][poll_id] = {
            'question': question,
            'options': options,
            'votes': {opt: 0 for opt in options},
            'voters': [],
            'active': True,
            'created_by': room_participants.get(room_id, {}).get(request.sid, 'Unknown')
        }

        emit('poll_created', {
            'poll_id': poll_id,
            'question': question,
            'options': options,
            'votes': {opt: 0 for opt in options}
        }, room=room_id)

    @socketio.on('poll_vote')
    def handle_poll_vote(data):
        """Handle poll voting"""
        from flask_socketio import emit
        room_id = data.get('room_id')
        poll_id = data.get('poll_id')
        option = data.get('option')
        user_name = room_participants.get(room_id, {}).get(request.sid)

        if not room_id or not poll_id or not option or not user_name:
            return

        if room_id not in room_polls or poll_id not in room_polls[room_id]:
            return

        poll = room_polls[room_id][poll_id]
        if not poll['active']:
            return

        if user_name in poll['voters']:
            emit('poll_error', {'message': 'Ou deja vote!'}, room=request.sid)
            return

        if option not in poll['options']:
            return

        poll['votes'][option] += 1
        poll['voters'].append(user_name)

        emit('poll_updated', {
            'poll_id': poll_id,
            'votes': poll['votes'],
            'total_votes': len(poll['voters'])
        }, room=room_id)

    @socketio.on('poll_close')
    def handle_poll_close(data):
        """Handle poll closing"""
        from flask_socketio import emit
        room_id = data.get('room_id')
        poll_id = data.get('poll_id')

        if not room_id or not poll_id or not _socket_owner(room_id, request.sid):
            return

        if room_id not in room_polls or poll_id not in room_polls[room_id]:
            return

        room_polls[room_id][poll_id]['active'] = False

        emit('poll_closed', {
            'poll_id': poll_id,
            'results': room_polls[room_id][poll_id]['votes']
        }, room=room_id)

    # ===== RAISE HAND EVENTS =====
    @socketio.on('raise_hand')
    def handle_raise_hand(data):
        """Handle raise hand"""
        from flask_socketio import emit
        room_id = data.get('room_id')
        user_name = room_participants.get(room_id, {}).get(request.sid)

        if not room_id or not user_name:
            return

        if room_id not in room_raised_hands:
            room_raised_hands[room_id] = []

        if user_name not in room_raised_hands[room_id]:
            room_raised_hands[room_id].append(user_name)

        emit('hand_raised', {
            'user_name': user_name,
            'raised_hands': room_raised_hands[room_id]
        }, room=room_id)

    @socketio.on('lower_hand')
    def handle_lower_hand(data):
        """Handle lower hand"""
        from flask_socketio import emit
        room_id = data.get('room_id')
        identity = _socket_member(room_id, request.sid)
        user_name = identity.get('user_name') if identity else None

        if not room_id or not user_name:
            return

        if room_id in room_raised_hands and user_name in room_raised_hands[room_id]:
            room_raised_hands[room_id].remove(user_name)

        emit('hand_lowered', {
            'user_name': user_name,
            'raised_hands': room_raised_hands[room_id]
        }, room=room_id)

    # ===== BREAKOUT ROOM EVENTS =====
    @socketio.on('breakout_create')
    def handle_breakout_create(data):
        """Handle breakout room creation"""
        from flask_socketio import emit
        room_id = data.get('room_id')
        rooms = data.get('rooms', [])

        if not room_id or not rooms or not _socket_owner(room_id, request.sid):
            return

        if room_id not in room_breakouts:
            room_breakouts[room_id] = {'breakout_rooms': []}

        breakout_rooms = []
        for r in rooms:
            br_id = str(uuid.uuid4())[:8]
            breakout_rooms.append({
                'id': br_id,
                'name': r.get('name', f'Sal {len(breakout_rooms)+1}'),
                'participants': []
            })

        room_breakouts[room_id]['breakout_rooms'] = breakout_rooms

        emit('breakout_created', {
            'breakout_rooms': breakout_rooms
        }, room=room_id)

    @socketio.on('breakout_join')
    def handle_breakout_join(data):
        """Handle joining a breakout room"""
        from flask_socketio import emit
        room_id = data.get('room_id')
        breakout_id = data.get('breakout_id')
        user_name = room_participants.get(room_id, {}).get(request.sid)

        if not room_id or not breakout_id or not user_name:
            return

        if room_id not in room_breakouts:
            return

        # Remove user from any current breakout
        for br in room_breakouts[room_id]['breakout_rooms']:
            if user_name in br['participants']:
                br['participants'].remove(user_name)

        # Add user to new breakout
        for br in room_breakouts[room_id]['breakout_rooms']:
            if br['id'] == breakout_id:
                br['participants'].append(user_name)
                break

        emit('breakout_updated', {
            'breakout_rooms': room_breakouts[room_id]['breakout_rooms']
        }, room=room_id)

    @socketio.on('breakout_return')
    def handle_breakout_return(data):
        """Handle returning from breakout room"""
        from flask_socketio import emit
        room_id = data.get('room_id')
        user_name = room_participants.get(room_id, {}).get(request.sid)

        if not room_id or not user_name:
            return

        if room_id not in room_breakouts:
            return

        for br in room_breakouts[room_id]['breakout_rooms']:
            if user_name in br['participants']:
                br['participants'].remove(user_name)

        emit('breakout_updated', {
            'breakout_rooms': room_breakouts[room_id]['breakout_rooms']
        }, room=room_id)

    # ===== MODERATION: Kick / Mute-Remote / Lock / Unlock =====
    @socketio.on('kick_participant')
    def handle_kick_participant(data):
        """Owner / Admin kicks + optionally bans a participant by SID."""
        from flask_socketio import emit
        room_id = data.get('room_id')
        target_sid = data.get('target_sid')
        do_ban = bool(data.get('ban'))
        if not room_id or not target_sid:
            return
        if not _socket_owner(room_id, request.sid):
            try:
                is_admin = current_user.is_authenticated and bool(getattr(current_user, 'is_admin', False))
            except Exception:
                is_admin = False
            if not is_admin:
                return

        target_name = room_participants.get(room_id, {}).get(target_sid)
        if not target_name:
            return

        # Optional: ban in memory (account key + display-name key so neither a
        # rename nor the same guest name gets back in).
        if do_ban:
            target_ident = room_socket_users.get(room_id, {}).get(target_sid) or {}
            room_banned.setdefault(room_id, set())
            room_banned[room_id].add(_identity_member_key(target_name, target_ident.get('user_id')))
            room_banned[room_id].add(_identity_member_key(target_name))

        # Tell target they are being removed
        emit('user_kicked', {
            'room_id': room_id,
            'reason': data.get('reason') or 'Yo retire ou nan sal la.'
        }, room=target_sid)

        # Broadcast to room
        emit('participant_removed', {
            'sid': target_sid,
            'user_name': target_name,
            'banned': do_ban,
            'by': room_participants.get(room_id, {}).get(request.sid, 'Admin'),
        }, room=room_id, skip_sid=target_sid)

        # Force SocketIO leave + prune state (mimics disconnect)
        try:
            from flask_socketio import leave_room as _so_leave
            _so_leave(room_id, sid=target_sid)
        except Exception:
            pass
        room_participants.get(room_id, {}).pop(target_sid, None)
        room_socket_users.get(room_id, {}).pop(target_sid, None)
        if room_id in active_rooms and target_name in active_rooms[room_id]['participants']:
            # Only remove from participants list if it was that sid's name (handle duplicates cautiously)
            names_left = list(room_participants.get(room_id, {}).values())
            if target_name not in names_left:
                active_rooms[room_id]['participants'].remove(target_name)
        _broadcast_participants(room_id)

    @socketio.on('mute_remote_audio')
    def handle_mute_remote_audio(data):
        from flask_socketio import emit
        room_id = data.get('room_id')
        target_sid = data.get('target_sid')
        if not room_id or not target_sid or not _socket_owner(room_id, request.sid):
            return
        emit('mute_audio_requested', {
            'sid': target_sid,
            'by': room_participants.get(room_id, {}).get(request.sid, 'Admin')
        }, room=target_sid)
        target_name = room_participants.get(room_id, {}).get(target_sid)
        emit('mute_notice', {
            'who': target_name, 'track': 'audio',
            'by': room_participants.get(room_id, {}).get(request.sid, 'Admin')
        }, room=room_id, skip_sid=target_sid)

    @socketio.on('mute_remote_video')
    def handle_mute_remote_video(data):
        from flask_socketio import emit
        room_id = data.get('room_id')
        target_sid = data.get('target_sid')
        if not room_id or not target_sid or not _socket_owner(room_id, request.sid):
            return
        emit('mute_video_requested', {
            'sid': target_sid,
            'by': room_participants.get(room_id, {}).get(request.sid, 'Admin')
        }, room=target_sid)
        target_name = room_participants.get(room_id, {}).get(target_sid)
        emit('mute_notice', {
            'who': target_name, 'track': 'video',
            'by': room_participants.get(room_id, {}).get(request.sid, 'Admin')
        }, room=room_id, skip_sid=target_sid)

    @socketio.on('update_room_locks')
    def handle_update_room_locks(data):
        """Owner toggles mic/cam/chat locked, waiting room, or room entry lock — persists DB where possible + emits."""
        from flask_socketio import emit
        room_id = data.get('room_id')
        if not room_id or not _socket_owner(room_id, request.sid):
            return

        active_rooms.setdefault(room_id, {
            'participants': [],
            'is_recording': False,
            'recording_started_by': None,
            'is_screen_sharing': False,
            'screen_sharer': None,
            'waiting_room': False,
            'room_locked': False,
        })
        ar = active_rooms[room_id]

        # RAM-first toggles
        for key in ('waiting_room', 'room_locked'):
            if key in data:
                try:
                    ar[key] = bool(data[key])
                except (TypeError, ValueError):
                    pass

        # DB-persisted columns (mic/cam/chat/class locked)
        room_row = KonferansRoom.query.filter_by(room_id=room_id, is_active=True).first()
        if room_row:
            changed = False
            for col in ('mic_locked', 'cam_locked', 'chat_locked', 'class_locked'):
                if col in data:
                    v = bool(data[col])
                    if getattr(room_row, col, None) != v:
                        try:
                            setattr(room_row, col, v)
                            changed = True
                        except Exception:
                            pass
            if changed:
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()

        # Force apply mic/cam lock to all participants right now
        if room_row and getattr(room_row, 'mic_locked', False):
            for sid in list(room_participants.get(room_id, {}).keys()):
                if sid != request.sid and not _socket_owner(room_id, sid):
                    try:
                        emit('mute_audio_requested', {
                            'sid': sid,
                            'by': getattr(room_row, 'creator_name', 'Pwomotè')
                        }, room=sid)
                    except Exception:
                        pass
        if room_row and getattr(room_row, 'cam_locked', False):
            for sid in list(room_participants.get(room_id, {}).keys()):
                if sid != request.sid and not _socket_owner(room_id, sid):
                    try:
                        emit('mute_video_requested', {
                            'sid': sid,
                            'by': getattr(room_row, 'creator_name', 'Pwomotè')
                        }, room=sid)
                    except Exception:
                        pass

        # Broadcast final state to the whole room (single emit — _broadcast_locks already targets the room)
        _broadcast_locks(room_id, room=room_row)

    # ===== WAITING ROOM: admission controls =====
    @socketio.on('admit_user')
    def handle_admit_user(data):
        from flask_socketio import join_room as _jr, emit as _e
        room_id = data.get('room_id')
        target_sid = data.get('target_sid')
        if not room_id or not target_sid or not _socket_owner(room_id, request.sid):
            return
        waiting = room_waiting.get(room_id, [])
        entry = next((w for w in waiting if w.get('sid') == target_sid), None)
        if not entry:
            return
        waiting.remove(entry)
        user_name = entry['user_name']
        target_uid = entry.get('user_id')
        # Remember the admission (account id when signed in) so the
        # post-admission page reload skips the queue.
        room_admitted.setdefault(room_id, set()).add(
            entry.get('identity_key') or _identity_member_key(user_name, target_uid))

        room_row = KonferansRoom.query.filter_by(room_id=room_id, is_active=True).first()
        try:
            _jr(room_id, sid=target_sid)
        except Exception:
            pass

        # Attach participant state (mirrors handle_join)
        active_rooms.setdefault(room_id, {
            'participants': [], 'is_recording': False,
            'recording_started_by': None, 'is_screen_sharing': False,
            'screen_sharer': None, 'waiting_room': False, 'room_locked': False,
        })
        if user_name not in active_rooms[room_id]['participants']:
            active_rooms[room_id]['participants'].append(user_name)
        room_participants.setdefault(room_id, {})
        room_participants[room_id][target_sid] = user_name
        room_socket_users.setdefault(room_id, {})
        room_socket_users[room_id][target_sid] = {
            'user_name': user_name, 'user_id': target_uid, 'is_owner': False,
        }

        peers = []
        for sid, nm in room_participants[room_id].items():
            if sid != target_sid:
                peers.append({'sid': sid, 'user_name': nm})

        _e('all_users', peers, room=target_sid)
        locks = {
            'mic_locked': bool(getattr(room_row, 'mic_locked', False)),
            'cam_locked': bool(getattr(room_row, 'cam_locked', False)),
            'chat_locked': bool(getattr(room_row, 'chat_locked', False)),
            'class_locked': bool(getattr(room_row, 'class_locked', False)),
            'waiting_room': bool(active_rooms[room_id].get('waiting_room')),
            'room_locked': bool(active_rooms[room_id].get('room_locked')),
        }
        _e('room_locks_updated', locks, room=target_sid)
        _e('admission_granted', {'message': 'Ou otorize! Antre nan sal la...'}, room=target_sid)

        # If mic/cam locked, force mute on admitted user immediately
        if locks['mic_locked']:
            try:
                _e('mute_audio_requested', {'sid': target_sid, 'by': 'Pwomotè'}, room=target_sid)
            except Exception:
                pass
        if locks['cam_locked']:
            try:
                _e('mute_video_requested', {'sid': target_sid, 'by': 'Pwomotè'}, room=target_sid)
            except Exception:
                pass

        # Notify existing participants
        _e('user_joined', {
            'sid': target_sid,
            'user_name': user_name,
            'participants': active_rooms[room_id]['participants'],
        }, room=room_id, skip_sid=target_sid)

        _broadcast_participants(room_id)
        _broadcast_waiting(room_id)

    @socketio.on('reject_user')
    def handle_reject_user(data):
        from flask_socketio import emit
        room_id = data.get('room_id')
        target_sid = data.get('target_sid')
        if not room_id or not target_sid or not _socket_owner(room_id, request.sid):
            return
        waiting = room_waiting.get(room_id, [])
        entry = next((w for w in waiting if w.get('sid') == target_sid), None)
        if not entry:
            return
        waiting.remove(entry)
        emit('admission_rejected', {
            'message': data.get('reason') or 'Pwomotè a pa aksepte ou antre nan sal la kounye a.'
        }, room=target_sid)
        _broadcast_waiting(room_id)

    @socketio.on('admit_all_waiting')
    def handle_admit_all_waiting(data):
        from flask_socketio import join_room as _jr, emit as _e
        room_id = data.get('room_id')
        if not room_id or not _socket_owner(room_id, request.sid):
            return
        waiting = list(room_waiting.get(room_id, []))
        for entry in waiting:
            target_sid = entry['sid']
            user_name = entry['user_name']
            target_uid = entry.get('user_id')
            room_admitted.setdefault(room_id, set()).add(
                entry.get('identity_key') or _identity_member_key(user_name, target_uid))
            try:
                _jr(room_id, sid=target_sid)
            except Exception:
                pass
            active_rooms.setdefault(room_id, {
                'participants': [], 'is_recording': False,
                'recording_started_by': None, 'is_screen_sharing': False,
                'screen_sharer': None, 'waiting_room': False, 'room_locked': False,
            })
            if user_name not in active_rooms[room_id]['participants']:
                active_rooms[room_id]['participants'].append(user_name)
            room_participants.setdefault(room_id, {})
            room_participants[room_id][target_sid] = user_name
            room_socket_users.setdefault(room_id, {})
            room_socket_users[room_id][target_sid] = {
                'user_name': user_name, 'user_id': target_uid, 'is_owner': False,
            }
            peers = [{'sid': sid, 'user_name': nm} for sid, nm in room_participants[room_id].items() if sid != target_sid]
            _e('all_users', peers, room=target_sid)
            _e('admission_granted', {'message': 'Ou otorize! Antre nan sal la...'}, room=target_sid)
            _e('user_joined', {
                'sid': target_sid, 'user_name': user_name,
                'participants': active_rooms[room_id]['participants'],
            }, room=room_id, skip_sid=target_sid)
        room_waiting[room_id] = []
        _broadcast_participants(room_id)
        _broadcast_waiting(room_id)

    # ===== BANDWIDTH / CONNECTION QUALITY =====
    @socketio.on('connection_stats')
    def handle_connection_stats(data):
        """Handle client connection quality stats"""
        room_id = data.get('room_id')
        stats = data.get('stats', {})

        if not room_id or not _socket_member(room_id, request.sid):
            return

        # Broadcast connection quality to room (for UI indicators)
        user_name = room_participants.get(room_id, {}).get(request.sid)
        if user_name:
            emit('peer_connection_quality', {
                'user_name': user_name,
                'quality': stats.get('quality', 'unknown')
            }, room=room_id, skip_sid=request.sid)

    @socketio.on('disconnect')
    def handle_disconnect():
        """Handle user disconnecting"""
        from flask_socketio import emit
        for room_id, participants in room_participants.items():
            if request.sid in participants:
                user_name = participants[request.sid]
                del participants[request.sid]
                # Capture identity BEFORE popping: needed to auto-close a live session
                _identity = room_socket_users.get(room_id, {}).pop(request.sid, None) or {}
                was_owner = bool(_identity.get('is_owner'))

                # Explicitly leave the SocketIO room to avoid ghost SID accumulation
                try:
                    from flask_socketio import leave_room as _so_leave_room
                    _so_leave_room(room_id)
                except Exception:
                    pass

                # Remove from active rooms
                if room_id in active_rooms and user_name in active_rooms[room_id]['participants']:
                    active_rooms[room_id]['participants'].remove(user_name)

                    # Stop screen sharing if the sharer disconnected
                    if active_rooms[room_id].get('screen_sharer') == user_name:
                        active_rooms[room_id]['is_screen_sharing'] = False
                        active_rooms[room_id]['screen_sharer'] = None
                        emit('screen_share_stopped', room=room_id)

                    # Remove from raised hands
                    if room_id in room_raised_hands and user_name in room_raised_hands[room_id]:
                        room_raised_hands[room_id].remove(user_name)
                        emit('hand_lowered', {
                            'user_name': user_name,
                            'raised_hands': room_raised_hands[room_id]
                        }, room=room_id)

                    # Remove from breakout rooms
                    if room_id in room_breakouts:
                        for br in room_breakouts[room_id]['breakout_rooms']:
                            if user_name in br['participants']:
                                br['participants'].remove(user_name)

                    # Notify others (sid lets clients destroy the peer + video tile)
                    emit('user_left', {
                        'sid': request.sid,
                        'user_name': user_name,
                        'participants': active_rooms[room_id]['participants']
                    }, room=room_id)

                # Auto-close a live session: the owner's browser IS the media
                # source of the broadcast, and an empty room has nobody left to
                # watch it. Without this the RAM state + DB row stay 'live'
                # forever and every participant keeps a ghost LIVE banner.
                if _session_get(room_id) and (was_owner or not participants):
                    _stop_stream_session(
                        room_id,
                        'owner_disconnect' if was_owner else 'room_empty'
                    )

                break

def generate_room_code():
    """Generate a unique 6-character room code"""
    while True:
        code = ''.join(random.choices(string.ascii_uppercase + string.digits, k=6))
        if not KonferansRoom.query.filter_by(room_code=code).first():
            return code

def generate_room_id():
    """Generate a unique room ID"""
    return str(uuid.uuid4())

@konferans_bp.route('/')
def index():
    """Konferans homepage — includes BBC-style media showcase for recordings & uploaded media."""
    showcase_media = []

    try:
        now_utc = datetime.utcnow()
        recordings = (
            KonferansRecording.query
            .filter(
                KonferansRecording.deleted_at.is_(None),
                or_(KonferansRecording.expires_at.is_(None),
                    KonferansRecording.expires_at >= now_utc),
            )
            .order_by(KonferansRecording.created_at.desc())
            .limit(24)
            .all()
        )
        for rec in recordings:
            # A device-source recording has no file under static/recordings —
            # linking it here would only produce a 404 tile on the homepage.
            if getattr(rec, 'stored_on_owner_device', False):
                continue
            room = KonferansRoom.query.filter_by(room_id=rec.room_id).first()
            ext = os.path.splitext(rec.filename)[1].lower()
            if ext in {'.png', '.jpg', '.jpeg', '.gif', '.webp', '.svg', '.bmp', '.ico'}:
                mtype = 'image'
            elif ext in {'.mp4', '.webm', '.mov', '.m4v', '.avi', '.mkv'}:
                mtype = 'video'
            elif ext in {'.mp3', '.wav', '.ogg', '.m4a', '.flac', '.aac'}:
                mtype = 'audio'
            else:
                mtype = 'document'
            showcase_media.append({
                'type': mtype,
                'title': getattr(rec, 'title', None) or (room.room_name if room else 'Konferans'),
                'url': url_for('static', filename=f'recordings/{rec.filename}'),
                'description': room.creator_name if room else 'Enrejistreman',
                'room_name': room.room_name if room else None,
                'created_at': rec.created_at.isoformat() if getattr(rec, 'created_at', None) else None,
                'file_size': rec.file_size,
            })
    except Exception as e:
        print(f"[konferans/index] recordings scan error: {e}")

    try:
        media_dir = os.path.abspath(os.path.join(os.getcwd(), 'static', 'uploads', 'konferans'))
        if os.path.isdir(media_dir):
            files = []
            for fn in os.listdir(media_dir)[:30]:
                fp = os.path.join(media_dir, fn)
                if not os.path.isfile(fp):
                    continue
                try:
                    st = os.stat(fp)
                except OSError:
                    continue
                files.append((fn, st.st_mtime, st.st_size))
            files.sort(key=lambda x: x[1], reverse=True)
            for fn, mt, sz in files[:12]:
                ext = os.path.splitext(fn)[1].lower()
                if ext in {'.png', '.jpg', '.jpeg', '.gif', '.webp', '.svg', '.bmp', '.ico'}:
                    mtype = 'image'
                elif ext in {'.mp4', '.webm', '.mov', '.m4v', '.avi', '.mkv'}:
                    mtype = 'video'
                elif ext in {'.mp3', '.wav', '.ogg', '.m4a', '.flac', '.aac'}:
                    mtype = 'audio'
                else:
                    mtype = 'document'
                showcase_media.append({
                    'type': mtype,
                    'title': os.path.splitext(fn)[0].split('_', 1)[-1][:60] or 'Medya',
                    'url': url_for('static', filename=f'uploads/konferans/{fn}'),
                    'description': 'Medya pataje nan Konferans',
                    'room_name': None,
                    'created_at': datetime.fromtimestamp(mt).isoformat(),
                    'file_size': sz,
                })
    except Exception as e:
        print(f"[konferans/index] uploads scan error: {e}")

    showcase_media = showcase_media[:16]

    return render_template(
        'konferans/index.html',
        showcase_media=showcase_media,
    )

@konferans_bp.route('/create_room', methods=['POST'])
@login_required
def create_room():
    """Create a new conference room.

    ONLY authenticated users can create rooms.
    creator_name / user_id / creator_whatsapp are ENFORCED from current_user
    (never trust client-supplied identity — prevents spoofing room ownership).
    """
    try:
        if request.is_json:
            data = request.get_json()
        else:
            data = request.form

        room_name = (data.get('room_name') or '').strip()
        access_mode = str(data.get('access_mode') or 'open').strip().lower()
        password = (data.get('password') or '').strip()
        try:
            scheduled_at = _parse_scheduled_at(data.get('scheduled_at'))
        except (TypeError, ValueError):
            return jsonify({
                'success': False,
                'error': 'Dat konferans la pa valab.',
            }), 400

        if not room_name:
            return jsonify({'success': False, 'error': 'Non sal la obligatwa.'}), 400
        if len(room_name) > 100:
            return jsonify({'success': False, 'error': 'Non sal la twò long (max 100 karaktè).'}), 400
        if access_mode not in ('open', 'code'):
            return jsonify({'success': False, 'error': 'Mòd aksè sal la pa valab.'}), 400
        if scheduled_at and scheduled_at <= datetime.utcnow():
            return jsonify({
                'success': False,
                'error': 'Dat konferans la dwe nan lavni.',
            }), 400

        creator_name = (current_user.name or current_user.pseudo or f"User{current_user.id}").strip()[:100]
        creator_whatsapp = getattr(current_user, 'whatsapp', None)

        room_id = generate_room_id()
        room_code = generate_room_code()

        hashed_password = None
        if access_mode == 'code':
            if len(password) < 6:
                return jsonify({'success': False, 'error': 'Kòd aksè la oblije gen omwen 6 karaktè.'}), 400
            if len(password) > 128:
                return jsonify({'success': False, 'error': 'Kòd aksè la twò long (max 128 karaktè).'}), 400
            hashed_password = generate_password_hash(password)

        new_room = KonferansRoom(
            room_id=room_id,
            room_code=room_code,
            room_name=room_name,
            creator_name=creator_name,
            access_mode=access_mode,
            password=hashed_password,
            user_id=current_user.id,
            creator_whatsapp=creator_whatsapp,
            is_active=True,
            scheduled_at=scheduled_at,
            started_at=None if scheduled_at else datetime.utcnow(),
            room_type='classic',
            max_participants=50,
        )

        db.session.add(new_room)
        db.session.commit()

        _ensure_room_runtime(room_id)

        base_url = request.host_url.rstrip('/')
        join_link = f"{base_url}/konferans/room/{room_code}?user_name={urllib.parse.quote(creator_name)}"

        return jsonify({
            'success': True,
            'room_code': room_code,
            'room_id': room_id,
            'access_mode': access_mode,
            'requires_code': access_mode == 'code',
            'scheduled_at': _scheduled_at_iso(new_room),
            'schedule_status': 'scheduled' if scheduled_at else 'live',
            'redirect': f'/konferans/room/{room_code}?user_name={urllib.parse.quote(creator_name)}',
            'message': f'Sal {room_name} kreye avèk siksè!',
            'join_link': join_link,
            'invite_code': room_code,
            'billing': {
                'free_minutes': FREE_MINUTES_DEFAULT,
                'gkach_per_hour': GKACH_PER_HOUR_DEFAULT,
                'reminder_every_min': REMINDER_INTERVAL_MIN,
            }
        })

    except Exception as e:
        db.session.rollback()
        print(f"Error creating room: {e}")
        return jsonify({'success': False, 'error': 'Erè nan kreasyon sal la.'}), 500

@konferans_bp.route('/start_room/<room_id>', methods=['POST'])
@login_required
def start_room(room_id):
    """Let the owner open a scheduled conference before its start time."""
    room = KonferansRoom.query.filter_by(room_id=room_id, is_active=True).first()
    if not room:
        return render_template(
            'error.html',
            error='Sal sa pa egziste oubyen li pa aktif.',
            error_code=404,
        ), 404
    if not _room_owner(room):
        return render_template(
            'error.html',
            error='Se pwopriyetè sal la ki kapab kòmanse li.',
            error_code=403,
        ), 403

    if not room.started_at:
        room.started_at = datetime.utcnow()
        db.session.commit()
    _ensure_room_runtime(room.room_id)
    creator_name = current_user.name or current_user.pseudo or 'Envite'
    return redirect(url_for(
        'konferans.room',
        room_code=room.room_code,
        user_name=creator_name,
    ))


@konferans_bp.route('/join_room', methods=['POST'])
@limiter.limit('10 per minute', methods=['POST'])
def join_room_route():
    """Join an existing conference room"""
    try:
        # Try JSON first, then form data
        if request.is_json:
            data = request.get_json()
        else:
            data = request.form

        room_code = data.get('room_code', '').strip().upper()
        user_name = data.get('user_name', '').strip()
        password = data.get('password', '').strip()

        if not room_code or not user_name:
            return jsonify({'success': False, 'message': 'Kòd sal la ak non ou obligatwa.'}), 400

        room = KonferansRoom.query.filter_by(room_code=room_code, is_active=True).first()
        if not room:
            return jsonify({'success': False, 'message': 'Sal sa pa egziste oubyen li pa aktif.'}), 404
        if _room_is_scheduled(room):
            return jsonify({
                'success': False,
                'message': 'Sal la poko louvri. Li pwograme pou yon dat apre.',
                'scheduled_at': _scheduled_at_iso(room),
                'schedule_status': 'scheduled',
            }), 403

        can_bypass = _room_owner(room)
        if not can_bypass:
            try:
                can_bypass = bool(current_user.is_authenticated and getattr(current_user, 'is_admin', False))
            except Exception:
                can_bypass = False

        requires_code = _room_requires_code(room)
        pw_key = f'konf_pw_ok_{room.room_id}'
        if requires_code and not can_bypass and not session.get(pw_key):
            if not room.password or not password or not check_password_hash(room.password, password):
                return jsonify({'success': False, 'message': 'Kòd aksè sa pa kòrèk.'}), 403
            # Remember the validation so the /room page and Socket.IO join agree.
            session[pw_key] = True

        _open_scheduled_room_if_due(room)

        return jsonify({
            'success': True,
            'room_id': room.room_id,
            'room_code': room.room_code,
            'access_mode': _room_access_mode(room),
            'requires_code': requires_code,
            'room_name': room.room_name,
            'creator_name': room.creator_name,
            'redirect': f'/konferans/room/{room.room_code}?user_name={urllib.parse.quote(user_name)}',
            'message': f'Byenvini nan sal {room.room_name}!'
        })

    except Exception as e:
        print(f"Error joining room: {e}")
        return jsonify({'success': False, 'message': 'Erè nan antre nan sal la.'}), 500

@konferans_bp.route('/check_room/<room_code>')
def check_room(room_code):
    """Check room existence and its link/code access requirement."""
    try:
        room_code = room_code.upper()
        room = KonferansRoom.query.filter_by(room_code=room_code, is_active=True).first()

        if not room:
            return jsonify({'exists': False})

        requires_code = _room_requires_code(room)
        return jsonify({
            'exists': True,
            'access_mode': _room_access_mode(room),
            'requires_code': requires_code,
            'has_password': requires_code,
            'scheduled_at': _scheduled_at_iso(room),
            'schedule_status': _room_schedule_state(room),
        })

    except Exception as e:
        print(f"Error checking room: {e}")
        return jsonify({'exists': False})

@konferans_bp.route('/room/<room_code>', methods=['GET', 'POST'])
@limiter.limit('10 per minute', methods=['POST'])
def room(room_code):
    """Conference room page"""
    try:
        room_code = room_code.upper()
        room = KonferansRoom.query.filter_by(room_code=room_code, is_active=True).first()

        if not room:
            return render_template(
                'error.html',
                error='Sal sa pa egziste oubyen li pa aktif.',
                error_code=404,
            ), 404

        # Display name: the one typed in the lobby, else the ACCOUNT name for a logged-in member
        # (they all showed up as 'Envite' before), else 'Envite'. Never empty, max 60 chars.
        account_name = ''
        if current_user.is_authenticated:
            account_name = (current_user.name or current_user.pseudo or '').strip()
        user_name = (request.args.get('user_name') or request.form.get('user_name')
                     or account_name or 'Envite').strip()[:60] or 'Envite'

        # Owner status must come from the authenticated account, never a name.
        is_owner = _room_owner(room)
        # Names are client-chosen: nobody but the owner may display the owner's name (impersonation).
        if not is_owner and (room.creator_name or '').strip().lower() == user_name.lower():
            user_name = f'{user_name} (envite)'[:60]

        # ACCESS-CODE GATE: protected rooms must be proven before the room
        # page is served (owner + admin bypass). The session flag is what the
        # Socket.IO 'join' handler also checks — direct links cannot bypass it.
        requires_code = _room_requires_code(room)
        access_mode = _room_access_mode(room)
        if requires_code and not is_owner:
            is_admin = False
            try:
                is_admin = bool(current_user.is_authenticated and getattr(current_user, 'is_admin', False))
            except Exception:
                is_admin = False
            pw_key = f'konf_pw_ok_{room.room_id}'
            if not is_admin and not session.get(pw_key):
                error = None
                status = 200
                if request.method == 'POST':
                    supplied = (request.form.get('password') or '').strip()
                    if room.password and supplied and check_password_hash(room.password, supplied):
                        session[pw_key] = True
                    else:
                        error = 'Kòd aksè sa pa kòrèk.'
                        status = 403
                if not session.get(pw_key):
                    return render_template(
                        'konferans/room_password.html',
                        room=room,
                        user_name=user_name,
                        error=error,
                    ), status

        schedule_state = _room_schedule_state(room)
        if schedule_state == 'scheduled':
            return render_template(
                'konferans/room_scheduled.html',
                room=room,
                user_name=user_name,
                is_owner=is_owner,
                join_link=f"{request.host_url.rstrip('/')}/konferans/room/{room.room_code}",
                access_mode=access_mode,
                requires_code=requires_code,
                scheduled_at_iso=_scheduled_at_iso(room),
            )
        if schedule_state == 'ready':
            _open_scheduled_room_if_due(room)

        # Initialize started_at on first owner join (backfill for legacy rooms)
        if is_owner and not room.started_at:
            room.started_at = datetime.utcnow()
            db.session.commit()

        base_url = request.host_url.rstrip('/')
        join_link = f"{base_url}/konferans/room/{room.room_code}"

        # Compute elapsed + billing state for owner UI
        billing_info = None
        if is_owner and room.started_at:
            now = datetime.utcnow()
            elapsed_sec = max(0, int((now - room.started_at).total_seconds()))
            billing_info = {
                'elapsed_seconds': elapsed_sec,
                'free_minutes': FREE_MINUTES_DEFAULT,
                'gkach_per_hour': GKACH_PER_HOUR_DEFAULT,
                'reminder_every_min': REMINDER_INTERVAL_MIN,
            }
            try:
                if current_user.is_authenticated and getattr(current_user, 'whatsapp', None):
                    billing_info['owner_balance'] = int(GkachService.get_balance(current_user.whatsapp) or 0)
                else:
                    billing_info['owner_balance'] = 0
            except Exception:
                billing_info['owner_balance'] = 0

            if room_id_key := room.room_id:
                if room_id_key not in active_rooms:
                    active_rooms[room_id_key] = {'participants': [], 'is_recording': False, 'recording_started_by': None}
                if 'billing' not in active_rooms[room_id_key]:
                    active_rooms[room_id_key]['billing'] = {
                        'gkach_charged_total': 0,
                        'last_reminder_minutes': 0,
                        'free_minutes': FREE_MINUTES_DEFAULT,
                        'gkach_per_hour': GKACH_PER_HOUR_DEFAULT,
                        'credit_bought_minutes': 0,
                        'last_charge_minute': FREE_MINUTES_DEFAULT,
                    }

        return render_template('konferans/room.html',
                             room=room,
                             user_name=user_name,
                             is_owner=is_owner,
                             join_link=join_link,
                             access_mode=access_mode,
                             requires_code=requires_code,
                             billing_info=billing_info,
                             free_minutes=FREE_MINUTES_DEFAULT,
                             gkach_per_hour=GKACH_PER_HOUR_DEFAULT,
                             reminder_every_min=REMINDER_INTERVAL_MIN,
                             # Server verdict drives the billing UI (monthly plan)
                             # instead of the browser-only countdown.
                             billing_gate=_safe_billing_gate(room),
                             allow_download=bool(getattr(room, 'allow_download', False)))

    except Exception as e:
        print(f"Error loading room: {e}")
        return "Erè nan chajman sal la.", 500


@konferans_bp.route('/api/billing/<room_id>', methods=['GET'])
@login_required
def get_billing_state(room_id):
    """Get current billing state for an owned conference room"""
    try:
        room = KonferansRoom.query.filter_by(room_id=room_id, is_active=True).first()
        if not room:
            return jsonify({'success': False, 'error': 'Sal sa pa egziste.'}), 404

        if not _room_owner(room):
            return jsonify({'success': False, 'error': 'Se sèl pwopriyetè sal la ki ka wè enfòmasyon sa yo.'}), 403

        gate = _safe_billing_gate(room)
        now = datetime.utcnow()
        started = room.started_at
        elapsed_sec = max(0, int((now - started).total_seconds())) if started else 0
        elapsed_min = elapsed_sec // 60

        state = active_rooms.get(room_id, {}).get('billing', {}) if room_id in active_rooms else {}

        owner_balance = 0
        try:
            if getattr(current_user, 'whatsapp', None):
                owner_balance = int(GkachService.get_balance(current_user.whatsapp) or 0)
        except Exception:
            owner_balance = 0

        # Subscription + free window + legacy credit are folded into the SAME
        # server gate used for locking; `entitled` and `locked` are now complements
        # and consistent even if the room was never joined by the owner from this worker.
        sub_state = {
            'status': gate.get('subscription_status'),
            'entitled': bool(gate.get('entitled')),
            'days_remaining': gate.get('days_remaining', 0),
            'expiration': gate.get('expiration'),
            'monthly_price': gate.get('monthly_price', KONFERANS_MONTHLY_PRICE),
        }

        return jsonify({
            'success': True,
            'elapsed_seconds': elapsed_sec,
            'elapsed_minutes': elapsed_min,
            'free_minutes': gate.get('free_minutes', FREE_MINUTES_DEFAULT),
            # --- monthly-plan fields (current billing model) ---
            'monthly_price': KONFERANS_MONTHLY_PRICE,
            'entitled': sub_state['entitled'],
            'subscription_status': sub_state['status'],
            'subscription_expiration': sub_state['expiration'],
            'days_remaining': sub_state['days_remaining'],
            'past_free_window': bool(gate.get('past_free_window')),
            'locked': bool(gate.get('locked')),
            # --- legacy pay-as-you-go fields (no longer charged) ---
            'gkach_per_hour': GKACH_PER_HOUR_DEFAULT,
            'reminder_every_min': REMINDER_INTERVAL_MIN,
            'owner_balance': owner_balance,
            'gkach_charged_total': state.get('gkach_charged_total', 0),
            'credit_bought_minutes': state.get('credit_bought_minutes', 0),
            'started_at': started.isoformat() if started else None,
        })

    except Exception as e:
        print(f"Error fetching billing: {e}")
        return jsonify({'success': False, 'error': 'Erè nan rekipere fakturasyon an.'}), 500


@konferans_bp.route('/api/subscription/<room_id>', methods=['GET'])
@login_required
def get_subscription_state(room_id):
    """Owner-only view of the monthly plan that keeps this room alive."""
    try:
        room = KonferansRoom.query.filter_by(room_id=room_id, is_active=True).first()
        if not room:
            return jsonify({'success': False, 'error': 'Sal sa pa egziste.'}), 404
        if not _room_owner(room):
            return jsonify({'success': False, 'error': 'Se sèl pwopriyetè sal la ki ka wè enfòmasyon sa yo.'}), 403

        state = konf_sub.state_for_user(current_user)
        state['success'] = True
        state['room_id'] = room_id
        state['free_minutes'] = FREE_MINUTES_DEFAULT
        try:
            state['owner_balance'] = int(GkachService.get_balance(current_user.whatsapp) or 0)
        except Exception:
            state['owner_balance'] = 0
        return jsonify(state)

    except Exception as e:
        print(f"Error fetching subscription: {e}")
        return jsonify({'success': False, 'error': 'Erè nan rekipere abònman an.'}), 500


@konferans_bp.route('/api/subscription/pay', methods=['POST'])
@login_required
def pay_subscription():
    """Buy/extend the KONFERANS monthly plan (500 Gkach x months).

    Idempotent on `idempotency_key`: a double-clicked "Peye" button or a
    retried request can never charge the owner twice.
    """
    try:
        data = request.get_json(silent=True) or request.form or {}
        months = data.get('months', 1)
        idem = str(data.get('idempotency_key') or '').strip()
        if not idem:
            # Legacy client that sends no key: derive one that stays stable for
            # a short window, so a double-submit is deduped instead of charging
            # twice (a random fallback made replay protection useless).
            window = int(datetime.utcnow().timestamp() // 120)
            room_ref = str(data.get('room_id') or '')[:64]
            idem = (f'auto-{getattr(current_user, "id", 0)}-'
                    f'{room_ref}-{months}-{window}')
            if len(idem) > 64:      # derived key: keep it stable but short
                idem = 'auto-' + hashlib.sha256(idem.encode()).hexdigest()[:48]
        room_id_ref = data.get('room_id')
        if room_id_ref is not None:
            room_id_ref = str(room_id_ref)[:128]
        code, payload = konf_sub.pay_months(current_user, months, idem,
                                            room_id=room_id_ref)
        return jsonify(payload), code
    except Exception as e:
        db.session.rollback()
        print(f"Error paying subscription: {e}")
        return jsonify({'success': False, 'error': 'Erè nan peman abònman an.'}), 500


@konferans_bp.route('/api/charge_hour/<room_id>', methods=['POST'])
@login_required
def charge_gkach_hour(room_id):
    """DEPRECATED alias for the old 250 Gkach/lè top-up.

    The route is kept because rooms opened before the monthly-plan change hold
    this URL in their open tab: buying "one hour" now buys one month (500 Gkach)
    of unlimited conferencing. New clients must call /api/subscription/pay.
    """
    try:
        room = KonferansRoom.query.filter_by(room_id=room_id, is_active=True).first()
        if not room:
            return jsonify({'success': False, 'error': 'Sal sa pa egziste.'}), 404

        if not _room_owner(room):
            return jsonify({'success': False, 'error': 'Se sèl pwopriyete sal la ki ka peye pou sal la.'}), 403

        # Stable for two minutes: a stale tab that retries cannot double-charge.
        window = int(datetime.utcnow().timestamp() // 120)
        idem = f'legacy-{getattr(current_user, "id", 0)}-{room_id}-{window}'
        if len(idem) > 64:
            idem = 'legacy-' + hashlib.sha256(idem.encode()).hexdigest()[:48]
        code, payload = konf_sub.pay_months(current_user, 1, idem, room_id=room_id)
        if payload.get('success'):
            # Keep the legacy response shape so stale tabs stay happy.
            payload['minutes_bought'] = 30 * 24 * 60  # a month is unlimited time
            payload['amount_charged'] = payload.get('amount_charged', KONFERANS_MONTHLY_PRICE)
            payload['message'] = (f'Abònman aktif! {payload.get("months", 1)} mwa '
                                  f'pou {payload.get("amount_charged")} Gkach — konferans ilimite.')
            payload['total_charged'] = payload.get('amount_charged')
            payload['credit_bought_minutes'] = payload['minutes_bought']
        return jsonify(payload), code

    except Exception as e:
        db.session.rollback()
        print(f"Error charging Gkach: {e}")
        return jsonify({'success': False, 'error': 'Erè nan peman Gkach la.'}), 500


@konferans_bp.route('/api/invite/<room_id>', methods=['GET'])
@login_required
def get_invite(room_id):
    """Generate/retrieve shareable invite link + code for a conference room."""
    try:
        room = KonferansRoom.query.filter_by(room_id=room_id, is_active=True).first()
        if not room:
            return jsonify({'success': False, 'error': 'Sal sa pa egziste.'}), 404

        if not _room_owner(room):
            return jsonify({'success': False, 'error': 'Se sèl pwopriyetè sal la ki ka jenere lyen envitasyon.'}), 403

        base_url = request.host_url.rstrip('/')
        join_link = f"{base_url}/konferans/room/{room.room_code}"
        requires_code = _room_requires_code(room)
        access_instruction = (
            'Kòd aksè: mande pwopriyetè a' if requires_code else 'Antre ak lyen an sèlman'
        )
        schedule_instruction = ''
        if getattr(room, 'scheduled_at', None):
            schedule_instruction = (
                f' | Dat: {room.scheduled_at.strftime("%Y-%m-%d %H:%M")} UTC'
            )
        share_text = (
            f'Renwete m nan Konferans Glory2Yah: {room.room_name} | '
            f'Kòd sal: {room.room_code} | Lyen: {join_link} | '
            f'{access_instruction}{schedule_instruction}'
        )

        return jsonify({
            'success': True,
            'room_code': room.room_code,
            'room_link': join_link,
            'access_mode': _room_access_mode(room),
            'requires_code': requires_code,
            'scheduled_at': _scheduled_at_iso(room),
            'schedule_status': _room_schedule_state(room),
            'room_name': room.room_name,
            'creator_name': room.creator_name,
            'join_link': join_link,
            'invite_code': room.room_code,
            'share_text': share_text,
            'whatsapp_share': f"https://wa.me/?text={urllib.parse.quote(share_text)}",
            'sms_share': f"sms:?body={urllib.parse.quote(share_text)}",
            'has_password': requires_code,
        })

    except Exception as e:
        print(f"Error fetching invite: {e}")
        return jsonify({'success': False, 'error': 'Erè nan jenere lyen envitasyon an.'}), 500

# --------------------------------------------------------------------------- #
# Facebook auto-Live: OAuth connect + connection status
# --------------------------------------------------------------------------- #
@konferans_bp.route('/facebook/connect/<room_id>')
@login_required
def facebook_connect(room_id):
    """Send the owner to Facebook to authorise a Page, then come back here."""
    room = KonferansRoom.query.filter_by(room_id=room_id, is_active=True).first()
    if not room:
        return "Sal sa pa egziste.", 404

    is_admin = bool(getattr(current_user, 'is_admin', False))
    if not _room_owner(room) and not is_admin:
        return "Se sèl pwopriyetè sal la ki ka konekte Facebook.", 403

    if not facebook_live.is_configured():
        return redirect(url_for('konferans.room', room_code=room.room_code, fb='not_configured'))
    if not facebook_live.encryption_available():
        return redirect(url_for('konferans.room', room_code=room.room_code, fb='no_crypto'))

    return redirect(facebook_live.oauth_dialog_url(
        _fb_redirect_uri(), _fb_make_state(room_id)
    ))


@konferans_bp.route('/facebook/callback')
@login_required
def facebook_callback():
    """OAuth redirect target: exchange the code, store the Page token encrypted."""
    state = request.args.get('state') or ''
    state_data = _fb_read_state(state) or {}
    # The OAuth round-trip must finish in the SAME account that started it:
    # a state minted for another user/room cannot attach a Page token here.
    try:
        state_uid = int(state_data.get('user_id'))
    except (TypeError, ValueError):
        state_uid = None
    if state_uid is None or state_uid != int(current_user.id):
        return "Lyen OAuth la pa valab pou kont sa a. Reprann operasyon an.", 403

    room_id = state_data.get('room_id')
    room = KonferansRoom.query.filter_by(room_id=room_id, is_active=True).first() if room_id else None
    if not room:
        return "Lyen OAuth la ekspire oswa sal la pa jwenn. Reprann operasyon an.", 400

    is_admin = bool(getattr(current_user, 'is_admin', False))
    if not _room_owner(room) and not is_admin:
        return "Se sèl pwopriyetè sal la ki ka konekte Facebook.", 403

    back = lambda status: redirect(url_for('konferans.room', room_code=room.room_code, fb=status))

    if request.args.get('error'):
        return back('denied')

    code = request.args.get('code')
    if not code:
        return back('error')

    try:
        short_token = facebook_live.exchange_code(code, _fb_redirect_uri())
        long_token = facebook_live.extend_user_token(short_token)
        pages = facebook_live.list_pages(long_token)
        if not pages:
            return back('no_pages')
        # Prefer the Page already linked to this account; only fall back to
        # the first Page returned when the user has never linked one.
        prev_conn = _fb_get_connection(current_user.id)
        chosen_page = pages[0]
        if prev_conn and prev_conn.account_id:
            for p in pages:
                if str(p.get('id') or '') == str(prev_conn.account_id):
                    chosen_page = p
                    break
        conn = _fb_save_connection(current_user.id, chosen_page)
        if not conn:
            return back('store_failed')
        return back('connected')
    except facebook_live.FacebookError as e:
        print(f"Facebook OAuth Graph error: {e.message}")
        return back('graph_error')
    except Exception as e:
        print(f"Facebook OAuth unexpected error: {e}")
        return back('error')


@konferans_bp.route('/api/facebook/status/<room_id>')
@login_required
def facebook_status(room_id):
    """Whether auto-Live is configured and whether THIS user linked a Page."""
    room = KonferansRoom.query.filter_by(room_id=room_id, is_active=True).first()
    if not room:
        return jsonify({'success': False, 'error': 'Sal sa pa egziste.'}), 404

    is_admin = bool(getattr(current_user, 'is_admin', False))
    if not _room_owner(room) and not is_admin:
        return jsonify({'success': False, 'error': 'Pa otorize.'}), 403

    conn = _fb_get_connection(current_user.id)
    return jsonify({
        'success': True,
        'configured': facebook_live.is_configured(),
        'encryption': facebook_live.encryption_available(),
        'connected': bool(conn and conn.token_enc),
        'page_name': conn.account_name if conn else None,
        'page_id': conn.account_id if conn else None,
        'connect_url': url_for('konferans.facebook_connect', room_id=room_id),
    })


@konferans_bp.route('/api/stream/start/<room_id>', methods=['POST'])
@login_required
def start_stream_session(room_id):
    """Owner/admin starts a live-stream session to a social platform.

    Body (JSON): {platform, ingest_url, stream_key, title}
    The raw stream key is never persisted — only a masked version.
    Broadcasts 'streaming_started' to the whole room.
    """
    fb_live_id = None
    fb_page_token = None
    session_stored = False
    try:
        room = KonferansRoom.query.filter_by(room_id=room_id, is_active=True).first()
        if not room:
            return jsonify({'success': False, 'error': 'Sal sa pa egziste.'}), 404

        is_admin = bool(getattr(current_user, 'is_admin', False))
        if not _room_owner(room) and not is_admin:
            return jsonify({'success': False, 'error': 'Se sèl pwopriyetè sal la ki ka kòmanse yon difizyon Live.'}), 403

        # Billing gate BEFORE any external side effect (no orphan Facebook broadcast).
        if not is_admin and _billing_locked_for(room_id):
            return jsonify({
                'success': False,
                'billing_locked': True,
                'error': 'Sal la fèmen paske tan gratis la fini. Abonnen pou 500 Gkach pa mwa anvan ou kòmanse yon Live.',
            }), 402

        data = request.get_json(silent=True) or {}
        platform = (data.get('platform') or '').strip().lower()

        if platform not in _STREAM_PLATFORMS:
            return jsonify({'success': False, 'error': 'Platfòm pa valid.'}), 400

        ingest_url = (data.get('ingest_url') or '').strip()
        stream_key = (data.get('stream_key') or '').strip()
        title = (data.get('title') or '').strip()[:255]

        # --- Facebook auto-Live: KONFERANS creates the broadcast and reads the
        # ingest URL + stream key itself, so the owner only clicks "Kòmanse Live".
        if platform == 'facebook' and data.get('use_facebook_api'):
            if _session_get(room_id):
                return jsonify({
                    'success': False,
                    'error': 'Yon difizyon Live deja an kous pou sal sa a.',
                    'session': _stream_session_payload(room_id),
                }), 409
            if not facebook_live.is_configured():
                return jsonify({
                    'success': False,
                    'error': 'Facebook otomatik pa konfigire sou sèvè a (FACEBOOK_APP_ID/Meta App manke).',
                }), 400
            conn = _fb_get_connection(current_user.id)
            page_token = facebook_live.decrypt_token(conn.token_enc) if conn else None
            if not page_token:
                return jsonify({
                    'success': False,
                    'error': 'Konekte kont Facebook ou anvan ou kòmanse Live otomatik la.',
                    'needs_connect': True,
                }), 400
            try:
                fb_live = facebook_live.create_live_video(
                    conn.account_id, page_token, title=title, description=title
                )
            except facebook_live.FacebookError as e:
                # Never leave a half-created session behind.
                db.session.rollback()
                return jsonify({'success': False, 'error': e.message, 'facebook_error': True}), 400
            ingest_url = fb_live['ingest_url']
            stream_key = fb_live['stream_key']
            fb_live_id = fb_live['live_id']
            fb_page_token = page_token

        # WhatsApp target = local conference save (no RTMP ingest needed here)
        if platform != 'whatsapp':
            if not ingest_url:
                _fb_end_live_best_effort(fb_live_id, fb_page_token)
                return jsonify({'success': False, 'error': 'Server URL (ingest) obligatwa pou difizyon RTMP.'}), 400
            if not (ingest_url.startswith('rtmp://') or ingest_url.startswith('rtmps://')):
                _fb_end_live_best_effort(fb_live_id, fb_page_token)
                return jsonify({'success': False, 'error': 'Server URL dwe kòmanse ak rtmp:// oubyen rtmps://.'}), 400
            ok_url, url_err = stream_relay.validate_ingest_url(ingest_url)
            if not ok_url:
                _fb_end_live_best_effort(fb_live_id, fb_page_token)
                return jsonify({'success': False, 'error': url_err}), 400
            if len(stream_key) < 4:
                _fb_end_live_best_effort(fb_live_id, fb_page_token)
                return jsonify({'success': False, 'error': 'Stream Key a obligatwa (minimum 4 karaktè).'}), 400

        if _session_get(room_id):
            # Lost a race with another start: close the Facebook broadcast we
            # just created so it is not left running on Meta's side with no feed.
            _fb_end_live_best_effort(fb_live_id, fb_page_token)
            return jsonify({
                'success': False,
                'error': 'Yon difizyon Live deja an kous pou sal sa a.',
                'session': _stream_session_payload(room_id),
            }), 409

        now = datetime.utcnow()
        masked = _mask_stream_key(stream_key)
        started_by = (getattr(current_user, 'name', None) or getattr(current_user, 'pseudo', None) or 'Owner')

        # Persist (masked key only)
        session_row = KonferansStreamSession(
            room_id=room_id,
            platform=platform,
            title=title or None,
            ingest_url=ingest_url or None,
            stream_key_masked=masked,
            status='live',
            started_at=now,
            started_by=started_by,
            platform_live_id=fb_live_id,
        )
        db.session.add(session_row)
        db.session.commit()

        needs_relay = platform != 'whatsapp'

        _session_set(room_id, {
            'platform': platform,
            'title': title or None,
            'ingest_url': ingest_url or None,
            'stream_key_masked': masked,
            'started_at': now,
            'session_db_id': session_row.id,
            'relay': False,
            # The ffmpeg publisher is spawned by the socket handler 'stream_start'
            # (handle_stream_start): it must live in the worker that receives the
            # MediaRecorder chunks, which a plain HTTP request cannot guarantee
            # once gunicorn runs more than one worker.
            'relay_pending': needs_relay,
            'relay_error': None,
            # Only ids, never the token: used to end the broadcast on stop.
            'facebook_live_id': fb_live_id,
            'facebook_user_id': int(current_user.id) if fb_live_id else None,
        })
        session_stored = True

        payload = _stream_session_payload(room_id) or {}
        _so_emit_stream('streaming_started', payload, room_id)

        plat = _STREAM_PLATFORMS[platform]
        return jsonify({
            'success': True,
            'message': (
                f"Live '{plat['label']}' kreye — difizyon an ap demare."
                if fb_live_id else
                (f"Live '{plat['label']}' anrejistre — difizyon reyèl la ap demare ak medya a."
                 if needs_relay else f"Difizyon Live '{plat['label']}' kòmanse!")
            ),
            'session': payload,
            'dashboard': plat.get('dashboard'),
            'help': plat.get('help'),
            'ingest_hint': plat.get('ingest_hint'),
            'relay': False,
            'relay_pending': needs_relay,
            'relay_error': None,
            # When KONFERANS created the broadcast itself, hand the ingest details
            # back to the OWNER's browser only (never persisted) so it can start
            # the relay, exactly like the manual path.
            'auto': bool(fb_live_id),
            'ingest_url': ingest_url if fb_live_id else None,
            'stream_key': stream_key if fb_live_id else None,
        })

    except Exception as e:
        db.session.rollback()
        # If a Facebook broadcast was created but the session was never stored,
        # end it; otherwise it would stay "live" on Meta without any feed.
        if fb_live_id and not session_stored:
            _fb_end_live_best_effort(fb_live_id, fb_page_token)
        print(f"Error starting stream: {e}")
        return jsonify({'success': False, 'error': 'Erè nan kòmansman difizyon an.'}), 500


@konferans_bp.route('/api/stream/stop/<room_id>', methods=['POST'])
@login_required
def stop_stream_session(room_id):
    """Owner/admin stops the active live-stream session for a room."""
    try:
        room = KonferansRoom.query.filter_by(room_id=room_id, is_active=True).first()
        if not room:
            return jsonify({'success': False, 'error': 'Sal sa pa egziste.'}), 404

        is_admin = bool(getattr(current_user, 'is_admin', False))
        if not _room_owner(room) and not is_admin:
            return jsonify({'success': False, 'error': 'Se sèl pwopriyetè sal la ki ka sispann difizyon an.'}), 403

        payload = _stop_stream_session(room_id, 'manual')
        if not payload:
            return jsonify({'success': False, 'error': 'Pa gen difizyon Live an kous.'}), 404

        return jsonify({
            'success': True,
            'message': 'Difizyon Live sispann.',
            'duration_seconds': payload.get('duration_seconds'),
        })

    except Exception as e:
        db.session.rollback()
        print(f"Error stopping stream: {e}")
        return jsonify({'success': False, 'error': 'Erè nan sispann difizyon an.'}), 500


@konferans_bp.route('/api/stream/status/<room_id>', methods=['GET'])
def stream_status(room_id):
    """Current live-stream state of a room (public — all participants see the banner)."""
    try:
        room = KonferansRoom.query.filter_by(room_id=room_id, is_active=True).first()
        if not room:
            return jsonify({'success': False, 'error': 'Sal sa pa egziste.'}), 404

        return jsonify({
            'success': True,
            'streaming': bool(_session_get(room_id)),
            'session': _stream_session_payload(room_id),
        })

    except Exception as e:
        print(f"Error fetching stream status: {e}")
        return jsonify({'success': False, 'error': 'Erè nan chajman estati difizyon an.'}), 500


@konferans_bp.route('/api/stream/platforms', methods=['GET'])
def stream_platforms():
    """Expose platform presets (labels, ingest hints, dashboard links)."""
    return jsonify({'success': True, 'platforms': _STREAM_PLATFORMS})


@konferans_bp.route('/upload_recording/<room_id>', methods=['POST'])
@login_required
def upload_recording(room_id):
    """Upload recording file — P2 FIX: login_required + owner/admin + ext/size limits."""
    try:
        if 'recording' not in request.files:
            return jsonify({'success': False, 'message': 'Pa gen dosye anrejistreman.'}), 400

        file = request.files['recording']
        if not file or file.filename == '':
            return jsonify({'success': False, 'message': 'Non dosye vid.'}), 400

        room = KonferansRoom.query.filter_by(room_id=room_id, is_active=True).first()
        if not room:
            return jsonify({'success': False, 'message': 'Sal sa pa egziste.'}), 404

        is_admin = False
        try:
            is_admin = bool(current_user.is_authenticated and getattr(current_user, 'is_admin', False))
        except Exception:
            is_admin = False

        is_owner = False
        try:
            if room.user_id and current_user.is_authenticated and room.user_id == current_user.id:
                is_owner = True
        except Exception:
            is_owner = False
        is_owner = _room_owner(room)
        if not is_owner and not is_admin:
            return jsonify({'success': False, 'message': 'Se sèl pwopriyetè oubyen admin ki ka anrejistre.'}), 403

        safe_fn = secure_filename(str(file.filename))
        _, ext = os.path.splitext(safe_fn.lower())
        if ext not in _ALLOWED_RECORDING_EXTS:
            return jsonify({
                'success': False,
                'message': f'Extansyon {ext or "enkoni"} pa otorize. Sèlman: {", ".join(sorted(_ALLOWED_RECORDING_EXTS))}.'
            }), 400

        max_bytes = _MAX_RECORDING_MB * 1024 * 1024
        cl = request.content_length
        if cl is not None and cl > max_bytes:
            return jsonify({
                'success': False,
                'message': f'Dosye a twò gwo. Maksimòm: {_MAX_RECORDING_MB} MB.'
            }), 413

        recordings_dir = os.path.join('static', 'recordings')
        os.makedirs(recordings_dir, exist_ok=True)

        safe_room = secure_filename(room_id)[:80] or 'room'
        filename = (
            f"recording_{safe_room}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
            f"_{secrets.token_hex(4)}{ext or '.webm'}"
        )
        file_path = os.path.join(recordings_dir, filename)
        file.save(file_path)

        try:
            actual_size = os.path.getsize(file_path)
        except OSError:
            actual_size = 0
        if actual_size > max_bytes:
            try:
                os.remove(file_path)
            except OSError:
                pass
            return jsonify({
                'success': False,
                'message': f'Dosye a depase {_MAX_RECORDING_MB} MB apre ekri. Li siprime.'
            }), 413

        recording = KonferansRecording(
            room_id=room_id,
            filename=filename,
            file_path=file_path,
            file_size=actual_size or None,
            expires_at=datetime.utcnow() + timedelta(days=7),
        )
        # Optional human title (WhatsApp audio-save / title-frame features).
        # getattr-guarded: old DBs without the column simply skip it.
        rec_title = (request.form.get('title') or '').strip()[:255]
        if rec_title:
            try:
                recording.title = rec_title
            except Exception:
                pass

        db.session.add(recording)
        db.session.commit()

        download_url = url_for('konferans.download_recording', filename=filename)
        absolute_download = f"{request.host_url.rstrip('/')}{download_url}"
        wa_text = f"Anrejistreman Konferans Glory2Yah: {rec_title or room.room_name} — Telechaje isit la: {absolute_download}"
        return jsonify({
            'success': True,
            'message': 'Anrejistreman telechaje avèk siksè!',
            'filename': filename,
            'title': rec_title or None,
            'file_size': actual_size or None,
            'expires_at': recording.expires_at.isoformat(),
            'download_url': download_url,
            'absolute_download_url': absolute_download,
            'whatsapp_share_url': f"https://wa.me/?text={urllib.parse.quote(wa_text)}",
        })

    except Exception as e:
        db.session.rollback()
        print(f"Error uploading recording: {e}")
        return jsonify({'success': False, 'message': 'Erè nan telechajman anrejistreman an.'}), 500

@konferans_bp.route('/api/recording/register', methods=['POST'])
@login_required
def register_device_recording():
    """Register the METADATA of a KONFERANS kept on the owner's device.

    The bytes never reach the server — the plan is that the conference lives on
    the room owner's device — so this only creates the row that lets
    participants discover a recording exists and ask for it. No file is
    written, and download_recording() will refuse to serve it.
    """
    try:
        data = request.get_json(silent=True) or request.form or {}
        room_id = (data.get('room_id') or '').strip()
        room = KonferansRoom.query.filter_by(room_id=room_id, is_active=True).first()
        if not room:
            return jsonify({'success': False, 'message': 'Sal sa pa egziste.'}), 404

        is_admin = False
        try:
            is_admin = bool(current_user.is_authenticated and getattr(current_user, 'is_admin', False))
        except Exception:
            is_admin = False
        if not _room_owner(room) and not is_admin:
            return jsonify({'success': False, 'message': 'Se sèl pwopriyetè sal la ki ka anrejistre konferans lan.'}), 403

        try:
            file_size = int(data.get('file_size') or 0)
        except (TypeError, ValueError):
            file_size = 0
        if file_size > _MAX_RECORDING_MB * 1024 * 1024:
            return jsonify({
                'success': False,
                'message': f'Dosye a twò gwo. Maksimòm: {_MAX_RECORDING_MB} MB.'
            }), 413

        ext = os.path.splitext(secure_filename(str(data.get('filename') or '')))[1].lower()
        if ext not in _ALLOWED_RECORDING_EXTS:
            ext = '.webm'
        filename = (f"recording_{room_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
                    f"_{secrets.token_hex(4)}{ext}")
        title = (data.get('title') or '').strip()[:255]
        try:
            count_hint = int(data.get('participant_count'))
        except (TypeError, ValueError):
            count_hint = len(active_rooms.get(room_id, {}).get('participants', []) or [])

        # Sentinel path instead of NULL: an existing database may still enforce
        # NOT NULL on file_path, and a 'device://' value never resolves to a
        # real file so no code path can accidentally serve it.
        recording = KonferansRecording(
            room_id=room_id,
            filename=filename,
            file_path=f'device://{room_id}/{filename}',
            file_size=file_size or None,
            expires_at=datetime.utcnow() + timedelta(days=30),
            stored_on_owner_device=True,
            owner_user_id=getattr(current_user, 'id', None),
            participant_count_hint=count_hint,
            title=title or None,
        )
        db.session.add(recording)
        db.session.commit()

        return jsonify({
            'success': True,
            'message': 'Anrejistreman an makònen ak sal la (sou dispozitif ou).',
            'recording_id': recording.id,
            'filename': filename,
            'title': title or None,
            'file_size': file_size or None,
            'device_source': True,
        }), 201

    except Exception as e:
        db.session.rollback()
        print(f"Error registering device recording: {e}")
        return jsonify({'success': False, 'message': 'Erè nan anrejistreman metadata la.'}), 500


def _clean_display_text(value, max_len):
    """Single-line plain text for the room window: no markup, no control characters, bounded."""
    text = re.sub(r'<[^>]*>', ' ', str(value or ''))
    text = re.sub(r'[\x00-\x1f\x7f]+', ' ', text)
    return re.sub(r'\s+', ' ', text).strip()[:max_len]


def _display_owner_room(room_id):
    room = KonferansRoom.query.filter_by(room_id=room_id, is_active=True).first()
    if not room:
        return None, (jsonify({'success': False, 'message': 'Sal sa pa egziste.'}), 404)
    if not _room_owner(room) and not getattr(current_user, 'is_admin', False):
        return None, (jsonify({'success': False, 'message': 'Se sèl pwopriyetè a ki ka chanje sal la.'}), 403)
    return room, None


@konferans_bp.route('/api/room/<room_id>/display', methods=['POST'])
@login_required
def update_room_display(room_id):
    """Owner (or admin) sets the room SUBTITLE and the SCROLLING TEXT shown to everyone; persisted and pushed live."""
    room, err = _display_owner_room(room_id)
    if err:
        return err
    data = request.get_json(silent=True) or request.form or {}
    subtitle = _clean_display_text(data.get('subtitle'), 120)
    ticker = _clean_display_text(data.get('ticker_text'), 300)
    try:
        room.room_subtitle = subtitle or None
        room.ticker_text = ticker or None
        db.session.commit()
    except Exception:
        db.session.rollback()
        return jsonify({'success': False, 'message': 'Pa ka sove tèks la kounye a.'}), 500
    payload = {'room_id': room_id, 'subtitle': subtitle, 'ticker_text': ticker}
    try:
        from app import socketio as _sio
        _sio.emit('room_display', payload, room=room_id)
    except Exception as exc:                                  # the value is saved even if the live push fails
        current_app.logger.warning('room_display broadcast failed: %s', exc)
    return jsonify({'success': True, **payload})


_FRAME_MAX_MB = 2
_FRAME_MAX_DIM = 4096
_FRAME_MIN_W, _FRAME_MIN_H = 100, 50


def _frame_folder():
    folder = os.path.join(current_app.static_folder, 'uploads', 'konferans', 'frames')
    os.makedirs(folder, exist_ok=True)
    return folder


def _delete_frame_file(url):
    """Remove a previously stored frame file (only inside our frames folder)."""
    try:
        if url and url.startswith('/static/uploads/konferans/frames/'):
            path = os.path.join(_frame_folder(), os.path.basename(url))
            if os.path.isfile(path):
                os.remove(path)
    except Exception:
        pass


def _broadcast_frame(room_id, url):
    try:
        from app import socketio as _sio
        _sio.emit('room_frame', {'room_id': room_id, 'url': url or ''}, room=room_id)
    except Exception as exc:
        current_app.logger.warning('room_frame broadcast failed: %s', exc)


@konferans_bp.route('/api/room/<room_id>/frame', methods=['POST'])
@login_required
@limiter.limit('20 per hour')
def upload_room_frame(room_id):
    """Owner uploads a transparent PNG frame shown over the video area of the room for EVERYONE.

    Checked (extension, size, real PNG signature, dimensions) and RE-ENCODED with Pillow, so metadata, trailing bytes
    and polyglot payloads never reach disk."""
    room, err = _display_owner_room(room_id)
    if err:
        return err
    f = request.files.get('frame')
    if not f or not f.filename:
        return jsonify({'success': False, 'message': 'Chwazi yon fichye PNG.'}), 400
    from app.utils.validators import validate_file_upload, ValidationError as _UploadError
    try:
        validate_file_upload(f, {'png'}, max_size_mb=_FRAME_MAX_MB)
    except _UploadError as ue:
        return jsonify({'success': False, 'message': str(ue)}), 400
    from PIL import Image
    try:
        f.stream.seek(0)
        img = Image.open(f.stream)
        if img.format != 'PNG':
            raise ValueError('not a PNG')
        w, h = img.size                                   # header only: checked BEFORE decoding (decompression bombs)
        if w > _FRAME_MAX_DIM or h > _FRAME_MAX_DIM or w < _FRAME_MIN_W or h < _FRAME_MIN_H:
            return jsonify({'success': False, 'message': f'Dimansyon yo dwe ant {_FRAME_MIN_W}x{_FRAME_MIN_H} ak {_FRAME_MAX_DIM}x{_FRAME_MAX_DIM} piksèl.'}), 400
        img.load()
        img = img.convert('RGBA')
    except Exception:
        return jsonify({'success': False, 'message': 'Imaj PNG la pa valid.'}), 400
    safe_room = re.sub(r'[^A-Za-z0-9_-]', '', room.room_id)[:40]
    name = f'{safe_room}-{uuid.uuid4().hex[:10]}.png'
    try:
        img.save(os.path.join(_frame_folder(), name), 'PNG', optimize=True)
    except Exception:
        return jsonify({'success': False, 'message': 'Pa ka sove kadr la.'}), 500
    old = room.frame_png
    try:
        room.frame_png = f'/static/uploads/konferans/frames/{name}'
        db.session.commit()
    except Exception:
        db.session.rollback()
        _delete_frame_file(f'/static/uploads/konferans/frames/{name}')
        return jsonify({'success': False, 'message': 'Pa ka sove kadr la.'}), 500
    _delete_frame_file(old)
    _broadcast_frame(room_id, room.frame_png)
    return jsonify({'success': True, 'url': room.frame_png})


@konferans_bp.route('/api/room/<room_id>/frame/remove', methods=['POST'])
@login_required
def remove_room_frame(room_id):
    room, err = _display_owner_room(room_id)
    if err:
        return err
    old = room.frame_png
    room.frame_png = None
    db.session.commit()
    _delete_frame_file(old)
    _broadcast_frame(room_id, '')
    return jsonify({'success': True, 'url': ''})


@konferans_bp.route('/api/room/<room_id>/allow_download', methods=['POST'])
@login_required
def set_allow_download(room_id):
    """Owner opts in/out of letting participants ask for the recording.

    Default is OFF, and even when ON nothing is transferred until the owner
    approves the individual request.
    """
    try:
        room = KonferansRoom.query.filter_by(room_id=room_id, is_active=True).first()
        if not room:
            return jsonify({'success': False, 'message': 'Sal sa pa egziste.'}), 404

        is_admin = False
        try:
            is_admin = bool(current_user.is_authenticated and getattr(current_user, 'is_admin', False))
        except Exception:
            is_admin = False
        if not _room_owner(room) and not is_admin:
            return jsonify({'success': False, 'message': 'Se sèl pwopriyetè oubyen admin ki ka chanje sa.'}), 403

        data = request.get_json(silent=True) or request.form or {}
        raw_allow = data.get('allow_download')
        if isinstance(raw_allow, bool):
            allow = raw_allow
        elif isinstance(raw_allow, (int, float)):
            allow = raw_allow != 0
        elif isinstance(raw_allow, str):
            # bool('false') was True: only explicit truthy strings turn it on.
            allow = raw_allow.strip().lower() in ('1', 'true', 'on', 'yes')
        else:
            allow = False
        try:
            room.allow_download = allow
            db.session.commit()
        except Exception:
            # Column missing on a database that was never migrated: refuse
            # rather than pretend the permission is on.
            db.session.rollback()
            return jsonify({
                'success': False,
                'message': 'Pa kapab aktive pèmisyon sa a kounye a (baz done pa mete ajou).'
            }), 500

        try:
            _so_emit_stream('download_policy', {
                'allow_download': allow,
                'changed_by': getattr(current_user, 'pseudo', None) or 'Pwopriyetè',
            }, room_id)
        except Exception:
            pass

        return jsonify({
            'success': True,
            'allow_download': allow,
            'message': ('Patisipan ka mande telechaje Konferans lan kounye a.'
                        if allow else 'Telechajman patisipan fèmen.'),
        })

    except Exception as e:
        print(f"Error updating download permission: {e}")
        return jsonify({'success': False, 'message': 'Erè nan modifye pèmisyon an.'}), 500


@konferans_bp.route('/api/recordings/<room_id>', methods=['GET'])
@login_required
def list_room_recordings(room_id):
    """What recordings exist for a room, and whether they can be requested.

    Participants only ever see the list when the owner switched the room-wide
    permission on; owners and admins always see it.
    """
    try:
        room = KonferansRoom.query.filter_by(room_id=room_id, is_active=True).first()
        if not room:
            return jsonify({'success': False, 'message': 'Sal sa pa egziste.'}), 404

        is_admin = False
        try:
            is_admin = bool(current_user.is_authenticated and getattr(current_user, 'is_admin', False))
        except Exception:
            is_admin = False
        is_owner = _room_owner(room)
        allow = bool(getattr(room, 'allow_download', False))
        if not (is_owner or is_admin or allow):
            return jsonify({'success': True, 'allow_download': False, 'items': []})

        rows = (KonferansRecording.active()
                .filter_by(room_id=room_id)
                .order_by(KonferansRecording.created_at.desc())
                .limit(20).all())
        items = []
        for rec in rows:
            device = bool(getattr(rec, 'stored_on_owner_device', False))
            items.append({
                'recording_id': rec.id,
                'filename': rec.filename,
                'title': getattr(rec, 'title', None),
                'file_size': rec.file_size,
                'created_at': rec.created_at.isoformat() if rec.created_at else None,
                'device_source': device,
                # Device-source files have no direct URL: they go through the
                # request/approve socket flow.
                'download_url': None if device else url_for('konferans.download_recording',
                                                            filename=rec.filename),
            })
        return jsonify({
            'success': True,
            'allow_download': allow,
            'is_owner': is_owner,
            'owner_online': bool(_owner_sid(room_id)) if room_id in active_rooms else False,
            'items': items,
        })

    except Exception as e:
        print(f"Error listing recordings: {e}")
        return jsonify({'success': False, 'message': 'Erè nan lis anrejistreman yo.'}), 500


@konferans_bp.route('/update_room_name', methods=['POST'])
def update_room_name():
    """Update room name — P2 FIX: owner check + broadcast + proper status codes."""
    try:
        if request.is_json:
            data = request.get_json()
        else:
            data = request.form

        room_id = data.get('room_id')
        room_name = (data.get('room_name') or '').strip()

        if not room_id or not room_name:
            return jsonify({'success': False, 'message': 'ID sal la ak non sal la obligatwa.'}), 400

        if len(room_name) > 100:
            return jsonify({'success': False, 'message': 'Non sal la twò long.'}), 400

        room = KonferansRoom.query.filter_by(room_id=room_id).first()
        if not room:
            return jsonify({'success': False, 'message': 'Sal sa pa egziste.'}), 404

        is_owner = _room_owner(room)
        try:
            if current_user.is_authenticated and getattr(current_user, 'is_admin', False):
                is_owner = True
        except Exception:
            pass
        if not is_owner:
            return jsonify({'success': False, 'message': 'Se sèl pwopriyetè oubyen admin ki ka chanje non sal la.'}), 403

        room.room_name = room_name
        db.session.commit()

        try:
            _so_emit_stream('room_name_changed', {
                'room_id': room_id,
                'room_name': room_name
            }, room_id)
        except Exception:
            pass

        return jsonify({
            'success': True,
            'message': f'Non sal la chanje an {room_name}!',
            'room_name': room_name
        })

    except Exception as e:
        db.session.rollback()
        print(f"Error updating room name: {e}")
        return jsonify({'success': False, 'message': 'Erè nan modifye non sal la.'}), 500

@konferans_bp.route('/download_recording/<filename>')
@login_required
def download_recording(filename):
    """Download recording file — P1 FIX: login_required + safe filename + dir traversal blocked"""
    try:
        recordings_dir = os.path.abspath(os.path.join(os.getcwd(), 'static', 'recordings'))
        if not os.path.isdir(recordings_dir):
            os.makedirs(recordings_dir, exist_ok=True)
        safe = secure_filename(str(filename))
        target = safe_join(recordings_dir, safe)
        if not target or not os.path.abspath(target).startswith(recordings_dir) or not os.path.isfile(target):
            return "Dosye a pa egziste oubyen se yon operasyon enterdi.", 404
        is_admin = False
        try:
            is_admin = bool(current_user.is_authenticated and current_user.is_admin)
        except Exception:
            is_admin = False
        rec = KonferansRecording.query.filter_by(filename=safe).first()
        if rec and getattr(rec, 'stored_on_owner_device', False):
            # Master copy lives on the owner's device: there is no server file
            # to hand out. The participant must go through the approval flow.
            return ("Konferans sa a sou dispozitif pwopriyetè a. "
                    "Tanpri mande apwobasyon li nan sal la."), 404
        if rec is None and not is_admin:
            # A stray file with no DB row is not a public recording.
            return "Dosye sa a pa disponib.", 403
        if rec is not None:
            expires_at = getattr(rec, 'expires_at', None)
            if expires_at is not None and expires_at < datetime.utcnow():
                return "Dosye sa a ekspire epi li pa disponib pou telechajman.", 410
            if not is_admin:
                room = KonferansRoom.query.filter_by(room_id=rec.room_id).first() if rec.room_id else None
                is_owner = _room_owner(room)
                if not is_owner:
                    return "Ou pa gen dwa telechaje dosye sa a.", 403
        return send_from_directory(recordings_dir, safe, as_attachment=True)

    except Exception as e:
        print(f"Error downloading recording: {e}")
        return "Erè nan telechajman dosye a.", 500


# '.svg' is deliberately NOT allowed: an SVG can carry <script> and would run in our own origin.
_ALLOWED_MEDIA_EXTS = {'.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp', '.ico',
                        '.mp4', '.webm', '.mov', '.m4v', '.avi', '.mkv',
                        '.mp3', '.wav', '.ogg', '.m4a', '.flac', '.aac',
                        '.pdf', '.doc', '.docx', '.txt'}
_MAX_MEDIA_MB = 50


@konferans_bp.route('/upload_media', methods=['POST'])
@login_required
def upload_media():
    """Upload media file (image, video, audio, document) — room owner only"""
    try:
        room_id = request.form.get('room_id', '').strip()
        if not room_id:
            return jsonify({'success': False, 'message': 'Room ID obligatwa.'}), 400

        # Verify room exists and is currently active
        room = KonferansRoom.query.filter_by(room_id=room_id, is_active=True).first()
        if not room:
            return jsonify({'success': False, 'message': 'Sal sa pa egziste oubyen li pa aktif.'}), 404

        is_owner = _room_owner(room)
        try:
            if current_user.is_authenticated and getattr(current_user, 'is_admin', False):
                is_owner = True
        except Exception:
            pass
        if not is_owner:
            # Locked class: participants cannot share media (owner/admin still can).
            if getattr(room, 'class_locked', False):
                return jsonify({'success': False, 'message': 'Mòd Klas aktif: pataje medya fèmen pou patisipan yo.'}), 403
            # Authorize through the socket identity (user id), not the display
            # name chosen in the lobby: a signed-in participant whose lobby name
            # differs from their account name is still a legitimate participant.
            uid = getattr(current_user, 'id', None)
            participants = room_socket_users.get(room_id, {}) or {}
            is_participant = False
            if uid is not None:
                for ident in participants.values():
                    try:
                        if ident.get('user_id') is not None and int(ident.get('user_id')) == int(uid):
                            is_participant = True
                            break
                    except (TypeError, ValueError):
                        continue
            if not current_user.is_authenticated or not is_participant:
                return jsonify({'success': False, 'message': 'Se patisipan ki nan sesyon an sèlman ki ka pataje medya.'}), 403

        # Check file present
        if 'media' not in request.files:
            return jsonify({'success': False, 'message': 'Pa gen dosye chwazi.'}), 400
        file = request.files['media']
        if not file or not file.filename:
            return jsonify({'success': False, 'message': 'Dosye vid.'}), 400

        # Validate extension
        fname = secure_filename(file.filename)
        ext = os.path.splitext(fname)[1].lower()
        if ext not in _ALLOWED_MEDIA_EXTS:
            return jsonify({'success': False, 'message': 'Tip dosye pa pèmèt.'}), 400

        # Content checks BEFORE anything is written: size, magic number for images/video/PDF,
        # double extensions and dangerous types (an HTML file named photo.png is refused).
        from app.utils.validators import validate_file_upload, ValidationError as _UploadError
        try:
            validate_file_upload(file, {e.lstrip('.') for e in _ALLOWED_MEDIA_EXTS}, max_size_mb=_MAX_MEDIA_MB)
        except _UploadError as ue:
            return jsonify({'success': False, 'message': str(ue)}), 400

        # Pre-check content_length (fast-fail before disk I/O)
        max_bytes = _MAX_MEDIA_MB * 1024 * 1024
        cl = request.content_length
        if cl is not None and cl > max_bytes:
            return jsonify({
                'success': False,
                'message': f'Dosye a twò gwo. Maksimòm: {_MAX_MEDIA_MB} MB.'
            }), 413

        # Save file
        media_dir = os.path.abspath(os.path.join(os.getcwd(), 'static', 'uploads', 'konferans'))
        os.makedirs(media_dir, exist_ok=True)
        safe_room = secure_filename(room_id)[:80] or 'room'
        unique_name = f"{safe_room}_{uuid.uuid4().hex[:12]}{ext}"
        file_path = os.path.join(media_dir, unique_name)
        file.save(file_path)

        # Check file size (post-write guard)
        file_size = os.path.getsize(file_path)
        if file_size > max_bytes:
            try:
                os.remove(file_path)
            except OSError:
                pass
            return jsonify({
                'success': False,
                'message': f'Dosye a depase {_MAX_MEDIA_MB} MB apre ekri. Li siprime.'
            }), 413

        # Build URL
        file_url = url_for('static', filename=f'uploads/konferans/{unique_name}')

        # Determine media type
        if ext in {'.png', '.jpg', '.jpeg', '.gif', '.webp', '.svg', '.bmp', '.ico'}:
            media_type = 'image'
        elif ext in {'.mp4', '.webm', '.mov', '.m4v', '.avi', '.mkv'}:
            media_type = 'video'
        elif ext in {'.mp3', '.wav', '.ogg', '.m4a', '.flac', '.aac'}:
            media_type = 'audio'
        else:
            media_type = 'document'

        return jsonify({
            'success': True,
            'url': file_url,
            'filename': unique_name,
            # Never echo a client filesystem path ("C:\\Users\\..."): basename only.
            'original_name': os.path.basename(str(file.filename).replace('\\', '/'))[:200],
            'media_type': media_type,
            'size': file_size
        })

    except Exception as e:
        print(f"Error uploading media: {e}")
        return jsonify({'success': False, 'message': 'Erè pandan telechajman dosye a.'}), 500