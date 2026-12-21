"""Server-side record of every login (one row per device/session) so a cookie can be REVOKED.

Flask-Login cookies are self-contained: without this table a copied session/remember cookie stays valid until it
expires (30 days / 1 year) even after the user logs out or changes the password.
"""
from datetime import datetime

from app import db


class AuthSession(db.Model):
    __tablename__ = 'auth_sessions'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    sid = db.Column(db.String(64), unique=True, nullable=False, index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    revoked_at = db.Column(db.DateTime, nullable=True)
    user_agent = db.Column(db.String(200), nullable=True)
