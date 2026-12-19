"""
KONSTRIKSYON TANP LAN — data models (integrated inside the EVÈNMAN module).

Additive only: new tables prefixed ``konstriksyon_``. No existing table is
modified. Works on SQLite (dev/test) and PostgreSQL (production) — portable
``String(36)`` UUID primary keys, no dialect-specific defaults.

Tables
------
* ``konstriksyon_contributions``      — one row per submitted contribution
                                        (financial HTG/USD or work day).
* ``konstriksyon_status_history``     — append-only audit trail of every
                                        status transition / admin action.
* ``konstriksyon_proof_files``        — payment proof files (private storage).
* ``konstriksyon_alert_outbox``       — durable WhatsApp admin alert queue with
                                        retry counters (never lost on outage).
"""
import uuid
from datetime import datetime

from app import db


def _uuid():
    return str(uuid.uuid4())


# Allowed status values (spec §7)
STATUS_PENDING = 'PENDING'
STATUS_CONFIRMED = 'CONFIRMED'
STATUS_REJECTED = 'REJECTED'
STATUS_WORK_PENDING = 'WORK_PENDING'
STATUS_WORK_CONFIRMED = 'WORK_CONFIRMED'
ALL_STATUSES = (
    STATUS_PENDING, STATUS_CONFIRMED, STATUS_REJECTED,
    STATUS_WORK_PENDING, STATUS_WORK_CONFIRMED,
)

CONTRIB_TYPE_HTG = 'money_htg'
CONTRIB_TYPE_USD = 'money_usd'
CONTRIB_TYPE_WORK = 'work_day'
ALL_CONTRIB_TYPES = (CONTRIB_TYPE_HTG, CONTRIB_TYPE_USD, CONTRIB_TYPE_WORK)

FINANCIAL_TYPES = (CONTRIB_TYPE_HTG, CONTRIB_TYPE_USD)


class KonstriksyonContribution(db.Model):
    """A financial contribution (HTG/USD) or a work-day proposal."""

    __tablename__ = 'konstriksyon_contributions'
    __table_args__ = (
        db.CheckConstraint(
            "contribution_type IN ('money_htg','money_usd','work_day')",
            name='ck_konstrib_type'),
        db.CheckConstraint(
            "status IN ('PENDING','CONFIRMED','REJECTED','WORK_PENDING','WORK_CONFIRMED')",
            name='ck_konstrib_status'),
        db.Index('ix_konstrib_status_created', 'status', 'created_at'),
    )

    id = db.Column(db.String(36), primary_key=True, default=_uuid)
    reference = db.Column(db.String(40), unique=True, nullable=False, index=True)

    # Contributor identity
    first_name = db.Column(db.String(120), nullable=False)
    last_name = db.Column(db.String(120), nullable=False)
    phone = db.Column(db.String(40), nullable=False)

    # Contribution
    contribution_type = db.Column(db.String(20), nullable=False)
    amount = db.Column(db.Numeric(14, 2), nullable=True)
    currency = db.Column(db.String(8), nullable=True)
    payment_method = db.Column(db.String(40), nullable=True)

    # Work-day fields
    work_skill = db.Column(db.String(255), nullable=True)
    work_availability = db.Column(db.Date, nullable=True)
    description = db.Column(db.Text, nullable=True)

    # Payment proof (private, first proof kept here for quick listing; every
    # uploaded file also lives in konstriksyon_proof_files).
    proof_filename = db.Column(db.String(255), nullable=True)
    proof_original_name = db.Column(db.String(255), nullable=True)
    proof_mime = db.Column(db.String(80), nullable=True)
    proof_size = db.Column(db.Integer, nullable=True)

    # Workflow / audit
    status = db.Column(db.String(20), nullable=False, default=STATUS_PENDING, index=True)
    admin_note = db.Column(db.Text, nullable=True)
    confirmed_at = db.Column(db.DateTime, nullable=True)
    confirmed_by_id = db.Column(db.Integer, nullable=True)
    confirmed_by_name = db.Column(db.String(255), nullable=True)
    rejected_at = db.Column(db.DateTime, nullable=True)
    rejected_by_id = db.Column(db.Integer, nullable=True)

    # Personal recognition link (only financial CONFIRMED get one)
    recognition_token = db.Column(db.String(128), unique=True, nullable=True, index=True)
    recognition_active = db.Column(db.Boolean, nullable=False, default=False)

    # "TEST" data is flagged so it can be excluded / cleaned up safely.
    is_test = db.Column(db.Boolean, nullable=False, default=False)
    ip_hash = db.Column(db.String(64), nullable=True)

    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow,
                           onupdate=datetime.utcnow)

    history = db.relationship(
        'KonstriksyonStatusHistory', backref='contribution', lazy='select',
        cascade='all, delete-orphan',
        order_by='KonstriksyonStatusHistory.created_at')
    proofs = db.relationship(
        'KonstriksyonProofFile', backref='contribution', lazy='select',
        cascade='all, delete-orphan',
        order_by='KonstriksyonProofFile.created_at')
    alerts = db.relationship(
        'KonstriksyonAlertOutbox', backref='contribution', lazy='select',
        cascade='all, delete-orphan',
        order_by='KonstriksyonAlertOutbox.created_at')

    # ── helpers ─────────────────────────────────────────────────────────────
    @property
    def full_name(self):
        return f"{(self.first_name or '').strip()} {(self.last_name or '').strip()}".strip()

    @property
    def display_name(self):
        """Public display name: Prénom + initial of last name keeps it warm
        while keeping the full name visible on the personal link."""
        return self.full_name

    @property
    def is_financial(self):
        return self.contribution_type in FINANCIAL_TYPES

    @property
    def is_work(self):
        return self.contribution_type == CONTRIB_TYPE_WORK

    @property
    def effective_currency(self):
        if self.currency:
            return self.currency
        if self.contribution_type == CONTRIB_TYPE_HTG:
            return 'HTG'
        if self.contribution_type == CONTRIB_TYPE_USD:
            return 'USD'
        return None

    @property
    def status_label(self):
        return {
            STATUS_PENDING: 'An Atant',
            STATUS_CONFIRMED: 'Konfime',
            STATUS_REJECTED: 'Rejte',
            STATUS_WORK_PENDING: 'Travay An Atant',
            STATUS_WORK_CONFIRMED: 'Travay Konfime',
        }.get(self.status, self.status)

    @property
    def is_public_confirmed_person(self):
        """Only confirmed *financial* contributors appear on the stela."""
        return (self.is_financial
                and self.status == STATUS_CONFIRMED
                and not self.is_test)

    def to_dict(self):
        return {
            'id': self.id,
            'reference': self.reference,
            'first_name': self.first_name,
            'last_name': self.last_name,
            'phone': self.phone,
            'contribution_type': self.contribution_type,
            'amount': float(self.amount) if self.amount is not None else None,
            'currency': self.effective_currency,
            'payment_method': self.payment_method,
            'work_skill': self.work_skill,
            'work_availability': (self.work_availability.isoformat()
                                  if self.work_availability else None),
            'description': self.description,
            'status': self.status,
            'confirmed_at': self.confirmed_at.isoformat() if self.confirmed_at else None,
            'confirmed_by_name': self.confirmed_by_name,
            'created_at': self.created_at.isoformat() if self.created_at else None,
        }

    def __repr__(self):
        return f'<KonstriksyonContribution {self.reference} {self.status}>'


class KonstriksyonStatusHistory(db.Model):
    """Append-only trail of status changes & admin actions."""

    __tablename__ = 'konstriksyon_status_history'

    id = db.Column(db.String(36), primary_key=True, default=_uuid)
    contribution_id = db.Column(
        db.String(36),
        db.ForeignKey('konstriksyon_contributions.id', ondelete='CASCADE'),
        nullable=False, index=True)
    event = db.Column(db.String(40), nullable=False, default='status_change')
    from_status = db.Column(db.String(20), nullable=True)
    to_status = db.Column(db.String(20), nullable=True)
    actor_id = db.Column(db.Integer, nullable=True)
    actor_name = db.Column(db.String(255), nullable=True)
    note = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    def to_dict(self):
        return {
            'id': self.id,
            'event': self.event,
            'from_status': self.from_status,
            'to_status': self.to_status,
            'actor_name': self.actor_name,
            'note': self.note,
            'created_at': self.created_at.isoformat() if self.created_at else None,
        }


class KonstriksyonProofFile(db.Model):
    """A private payment-proof file attached to a contribution."""

    __tablename__ = 'konstriksyon_proof_files'

    id = db.Column(db.String(36), primary_key=True, default=_uuid)
    contribution_id = db.Column(
        db.String(36),
        db.ForeignKey('konstriksyon_contributions.id', ondelete='CASCADE'),
        nullable=False, index=True)
    stored_name = db.Column(db.String(255), nullable=False)   # random name on disk
    original_name = db.Column(db.String(255), nullable=True)
    mime = db.Column(db.String(80), nullable=True)
    size = db.Column(db.Integer, nullable=True)
    is_supplementary = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    def to_dict(self):
        return {
            'id': self.id,
            'original_name': self.original_name,
            'mime': self.mime,
            'size': self.size,
            'is_supplementary': bool(self.is_supplementary),
            'created_at': self.created_at.isoformat() if self.created_at else None,
        }


class KonstriksyonAlertOutbox(db.Model):
    """Durable WhatsApp admin alert queue (at-least-once with retry).

    The submission is committed first, then an outbox row is written in the
    same transaction. Delivery is attempted immediately and, if it fails, the
    row stays ``pending`` so a retry sweep sends it later. ``dedupe_key``
    prevents unjustified duplicate sends for the same event.
    """

    __tablename__ = 'konstriksyon_alert_outbox'

    id = db.Column(db.String(36), primary_key=True, default=_uuid)
    contribution_id = db.Column(
        db.String(36),
        db.ForeignKey('konstriksyon_contributions.id', ondelete='CASCADE'),
        nullable=True, index=True)
    event_type = db.Column(db.String(40), nullable=False)
    dedupe_key = db.Column(db.String(140), unique=True, nullable=False, index=True)
    phone = db.Column(db.String(30), nullable=False, default='+50942882076')
    message = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(16), nullable=False, default='pending', index=True)
    attempts = db.Column(db.Integer, nullable=False, default=0)
    provider = db.Column(db.String(40), nullable=True)
    last_error = db.Column(db.String(500), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    last_attempt_at = db.Column(db.DateTime, nullable=True)
    sent_at = db.Column(db.DateTime, nullable=True)

    def to_dict(self):
        return {
            'id': self.id,
            'event_type': self.event_type,
            'status': self.status,
            'attempts': self.attempts,
            'provider': self.provider,
            'last_error': self.last_error,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'sent_at': self.sent_at.isoformat() if self.sent_at else None,
        }
