"""Revocable login sessions (see app/models/auth_session.py).

The cookie identity becomes "<user_id>.<sid>". user_loader accepts it only while the AuthSession row exists and is not
revoked. Legacy cookies (plain "<user_id>") are still accepted while AUTH_ACCEPT_LEGACY_COOKIES is true (default: smooth
rollout); set it to 0 once every active user has logged in again, so old/stolen legacy cookies die too.
"""
import secrets
from datetime import datetime

from flask import current_app, has_request_context, request
from flask_login import current_user, login_user as _flask_login_user

from app import db
from app.models.auth_session import AuthSession


def _new_sid():
    return secrets.token_urlsafe(32)[:48]


def login(user, **kwargs):
    """Create a revocable session for `user`, then log in (same arguments as flask_login.login_user)."""
    sid = _new_sid()
    ua = (request.headers.get('User-Agent', '')[:200] if has_request_context() else None)
    db.session.add(AuthSession(user_id=user.id, sid=sid, user_agent=ua))
    db.session.commit()
    user._auth_sid = sid
    return _flask_login_user(user, **kwargs)


def resolve(identity):
    """user_loader helper. Returns (user_id, sid_or_None) or None when the identity must be refused."""
    raw = str(identity or '')
    if '.' in raw:
        uid, sid = raw.split('.', 1)
        if not uid.isdigit():
            return None
        row = AuthSession.query.filter_by(user_id=int(uid), sid=sid).first()
        if row is None or row.revoked_at is not None:
            return None
        return int(uid), sid
    if not raw.isdigit():
        return None
    if not current_app.config.get('AUTH_ACCEPT_LEGACY_COOKIES', True):
        return None
    return int(raw), None


def current_sid():
    try:
        return getattr(current_user._get_current_object(), '_auth_sid', None)
    except Exception:
        return None


def revoke_current():
    """Logout: kill THIS device's session only."""
    sid = current_sid()
    if not sid:
        return 0
    n = AuthSession.query.filter_by(sid=sid, revoked_at=None).update({'revoked_at': datetime.utcnow()})
    db.session.commit()
    return n


def revoke_all(user_id, keep_sid=None):
    """Password change/reset, account deactivation: kill every session (optionally keeping the current one)."""
    q = AuthSession.query.filter(AuthSession.user_id == int(user_id), AuthSession.revoked_at.is_(None))
    if keep_sid:
        q = q.filter(AuthSession.sid != keep_sid)
    n = q.update({'revoked_at': datetime.utcnow()}, synchronize_session=False)
    db.session.commit()
    return n
