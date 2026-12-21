"""Per-user, per-day usage of the external LLM (requests + tokens) for quotas and cost control."""
from app import db


class GloryahIAUsage(db.Model):
    __tablename__ = 'gloryah_ia_usage'
    __table_args__ = (db.UniqueConstraint('user_id', 'day', name='uq_gloryah_ia_usage_user_day'),)

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    day = db.Column(db.String(10), nullable=False, index=True)       # YYYY-MM-DD (UTC)
    requests = db.Column(db.Integer, nullable=False, default=0)
    tokens = db.Column(db.Integer, nullable=False, default=0)
