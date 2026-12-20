"""
KONSTRIKSYON TANP LAN — business service layer.

Single source of truth for:
  * payment methods / minimum amounts (spec §4/§5)
  * submission validation + private proof storage (spec §4/§6/§16)
  * status workflow with idempotent transactions (spec §7/§10)
  * admin notifications: persisted in-app (NotificationHub) + durable WhatsApp
    outbox with retries (spec §8/§9 — reuses the existing WhatsApp provider
    chain in ``app.services.notification_service``; no second integration)
  * public counters + stela data (spec §12/§14)
  * personal recognition links (spec §11)
  * admin exports (spec §10)

Integration: mounted under the existing EVÈNMAN module (``/events``).
"""
import hashlib
import io
import logging
import os
import re
import secrets
import threading
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import quote

from flask import current_app
from sqlalchemy import func, text

from app import db
from app.models.konstriksyon import (
    ALL_CONTRIB_TYPES, ALL_STATUSES,
    CONTRIB_TYPE_HTG, CONTRIB_TYPE_USD, CONTRIB_TYPE_WORK, FINANCIAL_TYPES,
    STATUS_CONFIRMED, STATUS_PENDING, STATUS_REJECTED,
    STATUS_WORK_CONFIRMED, STATUS_WORK_PENDING,
    KonstriksyonAlertOutbox, KonstriksyonContribution,
    KonstriksyonProofFile, KonstriksyonStatusHistory,
)

logger = logging.getLogger(__name__)

# ═══════════════════════════ CONSTANTS ═══════════════════════════
SLUG = 'konstriksyon-tanp-lan'
PROJECT_NAME = 'KONSTRIKSYON TANP LAN'
PROJECT_TITLE = 'Konstriksyon Tanp lan'
PROJECT_SUBTITLE = 'Ansanm pou nou konstwi kay Bondye a'
PRINCIPAL_MESSAGE = (
    'Ann mete men ansanm pou nou konstwi kay Bondye a. Chak kontribisyon gen '
    'valè, chak jounen travay konte. Ansanm, n ap reyalize vizyon sa a.'
)
RECOGNITION_MESSAGE = (
    'MÈSI ANPIL! Kontribisyon ou konfime ofisyèlman. Non ou parèt sou Stèl '
    'Rekonesans Konstriksyon Tanp lan. Nou remèsye w paske w patisipe nan '
    'reyalizasyon pwojè sa a.'
)
PROOF_WHATSAPP_NUMBER = '50942882076'
PROOF_WHATSAPP_TEXT = (
    'Bonjou, mwen fè yon kontribisyon pou Konstriksyon Tanp lan. '
    'Men prèv peman mwen.'
)
ADMIN_WHATSAPP = '+50942882076'

# Transfer payment redirect: users paying via Western Union / CAM / MoneyGram
# (and similar money-transfer services) are sent to the WhatsApp contact
# button for 48592888 to finish the transfer / send the proof.
TRANSFER_WHATSAPP_NUMBER = '50948592888'
TRANSFER_WHATSAPP_DISPLAY = '+50948592888'
TRANSFER_WHATSAPP_LINK = 'https://wa.me/' + TRANSFER_WHATSAPP_NUMBER

# Static assets (official facade + promotional video copied into the project)
FACADE_IMAGE_STATIC = 'images/konstriksyon/facade_officielle.png'
VIDEO_STATIC = 'videos/konstriksyon/megd_video_promotionnelle.mp4'

# ═══════════════════════════ PAYMENT METHODS (spec §5) ═══════════════════════════
PAYMENT_METHODS = {
    'moncash': {
        'label': 'MonCash',
        'number': '+50948592888',
        'beneficiary': 'Stanley Desinat',
        'icon': '📱',
        'note': 'HTG — Ou ka voye depi aplikasyon MonCash ou.',
        'instructions': (
            'Ouvri aplikasyon MonCash ou, chwazi "Transfere lajan", antre '
            'nimewo +50948592888 (Stanley Desinat), ekri montan an epi konfime. '
            'Kenbe referans tranzaksyon an epi voye yon foto reçu a.'
        ),
    },
    'natcash': {
        'label': 'NatCash',
        'number': '+50942882076',
        'beneficiary': 'Stanley Desinat',
        'icon': '💳',
        'note': 'HTG — Ou ka voye depi aplikasyon NatCash ou.',
        'instructions': (
            'Ouvri aplikasyon NatCash ou, chwazi "Voye lajan", antre nimewo '
            '+50942882076 (Stanley Desinat), mete montan an epi konfime. '
            'Kenbe referans tranzaksyon an epi voye yon foto reçu a.'
        ),
    },
    'zelle': {
        'label': 'Zelle',
        'number': '+1 (954) 676-2093',
        'beneficiary': 'Wilmax Claude',
        'icon': '🏦',
        'note': 'USD — Depi aplikasyon bankè ou (Etazini).',
        'instructions': (
            'Nan aplikasyon bankè ou ki sipòte Zelle, chwazi Zelle, antre '
            '+1 (954) 676-2093 (Wilmax Claude), ekri montan an an USD epi '
            'voye. Fè yon kapti ekran konfimasyon an epi voye l.'
        ),
    },
    'wise': {
        'label': 'Wise',
        'number': '@stanleyd256',
        'beneficiary': 'Stanley Desinat',
        'icon': '🌍',
        'note': 'USD — Transfè entènasyonal via Wise.',
        'instructions': (
            'Ouvri Wise ou, chwazi "Voye lajan", antre @stanleyd256 '
            '(Stanley Desinat), chwazi USD epi konfime. Telechaje resi a epi '
            'voye l kòm prèv peman.'
        ),
    },
    'unibank': {
        'label': 'Unibank Gourdes',
        'number': '272201521280191',
        'beneficiary': 'Stanley Desinat',
        'icon': '🏛️',
        'note': 'HTG — Depo dirèk nan kont Unibank an goud.',
        'instructions': (
            'Ale nan yon ajans Unibank oswa itilize Unibank Mobile, fè yon '
            'depo nan kont 272201521280191 (Stanley Desinat) epi konsève '
            'bordereau a pou voye l kòm prèv peman.'
        ),
    },
    # ── Money-transfer services (redirect to WhatsApp 48592888) ──
    'western_union': {
        'label': 'Western Union',
        'number': '+50948592888',
        'beneficiary': 'Stanley Desinat',
        'icon': '🌍',
        'is_transfer': True,
        'note': 'Transfè lajan — Kontakte WhatsApp 48592888 pou detay transfè a.',
        'instructions': (
            'Chwazi Western Union nan aplikasyon oswa nan yon ajans, epi '
            'kontakte WhatsApp +50948592888 pou konfime non benefisyè a, '
            'peyi destinasyon an ak montan an. Kenbe resi transfè a epi '
            'voye l kòm prèv peman.'
        ),
    },
    'cam': {
        'label': 'CAM',
        'number': '+50948592888',
        'beneficiary': 'Stanley Desinat',
        'icon': '💸',
        'is_transfer': True,
        'note': 'Transfè lajan — Kontakte WhatsApp 48592888 pou detay transfè a.',
        'instructions': (
            'Itilize sèvis transfè CAM (CAM Transfer) epi kontakte WhatsApp '
            '+50948592888 pou konfime non benefisyè a, peyi destinasyon an '
            'ak montan an. Kenbe resi transfè a epi voye l kòm prèv peman.'
        ),
    },
    'moneygram': {
        'label': 'MoneyGram',
        'number': '+50948592888',
        'beneficiary': 'Stanley Desinat',
        'icon': '💵',
        'is_transfer': True,
        'note': 'Transfè lajan — Kontakte WhatsApp 48592888 pou detay transfè a.',
        'instructions': (
            'Chwazi MoneyGram nan aplikasyon oswa nan yon ajans, epi '
            'kontakte WhatsApp +50948592888 pou konfime non benefisyè a, '
            'peyi destinasyon an ak montan an. Kenbe resi transfè a epi '
            'voye l kòm prèv peman.'
        ),
    },
    'other_transfer': {
        'label': 'Lòt transfè lajan',
        'number': '+50948592888',
        'beneficiary': 'Stanley Desinat',
        'icon': '🔁',
        'is_transfer': True,
        'note': 'Ria, Unitransfer, CashPot oswa lòt sèvis — Kontakte WhatsApp 48592888.',
        'instructions': (
            'Pou nenpòt lòt sèvis transfè lajan (Ria, Unitransfer, CashPot, '
            'elatriye), kontakte WhatsApp +50948592888 pou konfime kijan pou '
            'w fè transfè a epi pou voye resi a kòm prèv peman.'
        ),
    },
}

MIN_HTG = Decimal('2500')
MIN_USD = Decimal('20')
MAX_AMOUNT = Decimal('10000000')  # sanity cap to reject absurd/malicious values

PROOF_EXTENSIONS = {'jpg', 'jpeg', 'png', 'pdf'}
PROOF_MAX_BYTES = 8 * 1024 * 1024  # 8 MB
PROOF_MAGIC = {
    'jpg': (b'\xff\xd8\xff',),
    'jpeg': (b'\xff\xd8\xff',),
    'png': (b'\x89PNG\r\n\x1a\n',),
    'pdf': (b'%PDF-',),
}
PROOF_MIME = {
    'jpg': 'image/jpeg', 'jpeg': 'image/jpeg',
    'png': 'image/png', 'pdf': 'application/pdf',
}
PROOF_WHATSAPP_LINK = (
    'https://wa.me/' + PROOF_WHATSAPP_NUMBER + '?text='
    + PROOF_WHATSAPP_TEXT.replace(' ', '%20')
)

PHONE_RE = re.compile(r'^[+0-9()\-.\s]{7,22}$')

# Events that notify the administrator (spec §8)
ALERT_NEW_FINANCIAL = 'new_financial'
ALERT_NEW_WORK = 'new_work'
ALERT_PROOF = 'new_proof'
ALERT_PROOF_SUPPLEMENTARY = 'supplementary_proof'
ALERT_SUBMISSION_UPDATE = 'submission_update'
# Events that notify the contributor (spec §15)
ALERT_CONTRIB_RECEIVED = 'contrib_received'
ALERT_CONTRIB_CONFIRMED = 'contrib_confirmed'
ALERT_CONTRIB_REJECTED = 'contrib_rejected'
ALERT_WORK_CONFIRMED = 'work_confirmed'


# ═══════════════════════════ helpers ═══════════════════════════
def _clean(value, limit=2000):
    if value is None:
        return ''
    if not isinstance(value, str):
        value = str(value)
    value = value.replace('\x00', '')
    value = re.sub(r'<[^>]*>', '', value)
    return re.sub(r'[ \t]+', ' ', value).strip()[:limit]


def _clean_multiline(value, limit=2000):
    if value is None:
        return ''
    if not isinstance(value, str):
        value = str(value)
    value = value.replace('\x00', '')
    value = re.sub(r'<[^>]*>', '', value)
    return value.strip()[:limit]


def _hash_ip(ip):
    try:
        salt = current_app.config.get('SECRET_KEY', '') or ''
        return hashlib.sha256((str(ip or '') + salt).encode('utf-8')).hexdigest()
    except Exception:
        return None


def _is_valid_phone(v):
    return bool(isinstance(v, str) and PHONE_RE.match(v.strip())
                and 7 <= len(re.sub(r'\D', '', v)) <= 15)


def _digits(value):
    return ''.join(c for c in str(value or '') if c.isdigit())


def _parse_decimal(raw):
    if raw is None:
        return None
    s = str(raw).strip().replace(' ', '').replace(',', '.')
    # Drop currency symbols / letters the user might paste
    s = re.sub(r'[^0-9.]', '', s)
    if not s or s.count('.') > 1:
        return None
    try:
        return Decimal(s)
    except (InvalidOperation, ValueError):
        return None


def _parse_date(raw):
    if not raw:
        return None
    try:
        return date.fromisoformat(str(raw).strip()[:10])
    except Exception:
        return None


def is_transfer_method(key):
    """True when the payment method is a money-transfer service."""
    method = PAYMENT_METHODS.get(str(key or '').strip().lower())
    return bool(method and method.get('is_transfer'))


def transfer_whatsapp_link(method_key=None, contribution=None):
    """WhatsApp 48592888 link used to redirect transfer payers."""
    method = PAYMENT_METHODS.get(str(method_key or '').strip().lower()) or {}
    label = method.get('label') or 'Transfè lajan'
    parts = ['Bonjou, mwen vle peye yon kontribisyon pou KONSTRIKSYON TANP LAN.']
    parts.append(f'Mwayen peman: {label}.')
    if contribution is not None:
        ref = getattr(contribution, 'reference', None)
        if ref:
            parts.append(f'Referans: {ref}.')
        try:
            amount = _fmt_amount(contribution)
        except Exception:
            amount = ''
        if amount:
            parts.append(f'Montan: {amount}.')
    parts.append('Tanpri di m kijan pou m fè transfè a epi ki enfòmasyon pou m voye.')
    return TRANSFER_WHATSAPP_LINK + '?text=' + quote(' '.join(parts), safe='')


def payment_methods_list():
    """Ordered list for templates (never mutates the dict)."""
    out = []
    for key, m in PAYMENT_METHODS.items():
        item = dict(m)
        item['key'] = key
        item['is_transfer'] = bool(m.get('is_transfer'))
        item['whatsapp_link'] = (
            transfer_whatsapp_link(key) if item['is_transfer'] else '')
        out.append(item)
    return out


def proof_dir():
    """Private directory for payment proofs (never under static/)."""
    cfg = None
    try:
        cfg = current_app.config.get('KONSTRIKSYON_PROOF_DIR')
    except Exception:
        cfg = None
    if not cfg:
        # instance_path = <project>/instance (persistent disk on Render)
        base = current_app.instance_path
        cfg = os.path.join(base, 'uploads', 'konstriksyon_proofs')
    os.makedirs(cfg, exist_ok=True)
    return cfg


def _detect_test(first_name, last_name, description):
    """Mark clearly identified TEST data so it can be safely cleaned up."""
    fn = (first_name or '').strip().upper()
    ln = (last_name or '').strip().upper()
    desc = (description or '').strip().upper()
    if desc.startswith('[TEST]') or desc.startswith('TEST ') or 'TEST-KONSTRIKSYON' in desc:
        return True
    if fn == 'TEST' and ln == 'CONTRIBUTION':
        return True
    return False


# ═══════════════════════════ validation ═══════════════════════════
def validate_contribution(data):
    """Validate raw form data. Returns (cleaned_dict, errors_list)."""
    errors = []
    d = {
        'first_name': _clean(data.get('first_name'), 120),
        'last_name': _clean(data.get('last_name'), 120),
        'phone': _clean(data.get('phone'), 40),
        'contribution_type': _clean(data.get('contribution_type'), 20),
        'payment_method': _clean(data.get('payment_method'), 40) or None,
        'work_skill': _clean(data.get('work_skill'), 255) or None,
        'work_availability': None,
        'description': _clean_multiline(data.get('description'), 2000) or None,
        'amount': None,
        'currency': None,
    }

    if not d['first_name'] or len(d['first_name']) < 2:
        errors.append('Non an obligatwa (2 karaktè minimòm).')
    if not d['last_name'] or len(d['last_name']) < 2:
        errors.append('Siyati a obligatwa (2 karaktè minimòm).')
    if not _is_valid_phone(d['phone']):
        errors.append('Telefòn / WhatsApp a pa valab. Egzanp: +509 4X XX XX XX.')
    if d['contribution_type'] not in ALL_CONTRIB_TYPES:
        errors.append('Chwazi yon tip kontribisyon ki valab.')

    if d['contribution_type'] in FINANCIAL_TYPES:
        expected_currency = 'HTG' if d['contribution_type'] == CONTRIB_TYPE_HTG else 'USD'
        d['currency'] = expected_currency
        amount = _parse_decimal(data.get('amount'))
        d['amount'] = amount
        minimum = MIN_HTG if expected_currency == 'HTG' else MIN_USD
        if amount is None:
            errors.append(f'Montan an obligatwa (minimòm {minimum} {expected_currency}).')
        elif amount < minimum:
            errors.append(
                f'Montan an twò piti. Minimòm pou {expected_currency} se {minimum} {expected_currency}.')
        elif amount > MAX_AMOUNT:
            errors.append('Montan an depase limit otorize a. Kontakte administrasyon an.')
        if not d['payment_method'] or d['payment_method'] not in PAYMENT_METHODS:
            errors.append('Chwazi yon mwayen peman ki valab.')
    elif d['contribution_type'] == CONTRIB_TYPE_WORK:
        # Work day: no money is ever required.
        d['currency'] = None
        d['amount'] = None
        d['payment_method'] = None
        if not d['work_skill']:
            errors.append('Metye oswa konpetans ou obligatwa pou yon jounen travay.')
        avail = _parse_date(data.get('work_availability'))
        d['work_availability'] = avail
        if not avail:
            errors.append('Dat disponibilite a obligatwa (fòma AAAA-MM-JJ).')
        else:
            try:
                today = datetime.now(timezone.utc).date()
                if avail < today:
                    errors.append('Dat disponibilite a pa ka nan pase.')
            except Exception:
                pass

    # Honeypot (bots)
    if _clean(data.get('website'), 200):
        errors.append('Deteksyon spam.')

    return d, errors


def validate_proof_file(file_storage):
    """Validate an uploaded proof. Returns (ext, bytes, error)."""
    if file_storage is None:
        return None, None, 'Pa gen fichye.'
    filename = (getattr(file_storage, 'filename', '') or '').strip()
    if not filename:
        return None, None, 'Pa gen fichye.'
    if '.' not in filename:
        return None, None, 'Fichye a pa gen yon ekstansyon valab.'
    ext = filename.rsplit('.', 1)[1].lower().strip()
    if ext not in PROOF_EXTENSIONS:
        return None, None, 'Fòma pa aksepte. Sèlman JPG, JPEG, PNG oswa PDF.'
    try:
        stream = file_storage.stream
        stream.seek(0, os.SEEK_END)
        size = stream.tell()
        stream.seek(0)
        if size <= 0:
            return None, None, 'Fichye a vid.'
        if size > PROOF_MAX_BYTES:
            return None, None, 'Fichye a twò gwo (maksimòm 8 MB).'
        head = stream.read(8)
        stream.seek(0)
        if ext in ('jpg', 'jpeg'):
            ok = head.startswith(b'\xff\xd8\xff')
        elif ext == 'png':
            ok = head.startswith(b'\x89PNG\r\n\x1a\n')
        else:  # pdf
            ok = head.startswith(b'%PDF-')
        if not ok:
            return None, None, 'Kontni fichye a pa koresponn ak fòma li.'
        content = stream.read()
        stream.seek(0)
        if len(content) > PROOF_MAX_BYTES:
            return None, None, 'Fichye a twò gwo (maksimòm 8 MB).'
        return ext, content, None
    except Exception as exc:
        logger.warning('proof validation failed: %s', exc)
        return None, None, 'Nou pa t kapab li fichye a. Tanpri eseye ankò.'


def _store_proof_bytes(ext, content):
    """Persist proof bytes with a random, unguessable name. Returns stored name."""
    directory = proof_dir()
    name = f'{uuid.uuid4().hex}.{ext}'
    path = os.path.join(directory, name)
    with open(path, 'wb') as fh:
        fh.write(content)
    try:
        os.chmod(path, 0o600)
    except Exception:
        pass
    return name


def store_supplementary_proof(contribution, file_storage, actor='Publikan'):
    """Attach a supplementary proof to an existing contribution.

    Returns (proof_row, error). Never changes the contribution status.
    """
    ext, content, error = validate_proof_file(file_storage)
    if error:
        return None, error
    # Do not accept new proofs on rejected / already-confirmed files
    if contribution.status in (STATUS_REJECTED, STATUS_CONFIRMED, STATUS_WORK_CONFIRMED):
        return None, 'Nou pa kapab ajoute prèv sou yon dosye ki deja fèmen.'
    stored = _store_proof_bytes(ext, content)
    proof = KonstriksyonProofFile(
        contribution_id=contribution.id,
        stored_name=stored,
        original_name=_clean(getattr(file_storage, 'filename', ''), 255),
        mime=PROOF_MIME.get(ext, 'application/octet-stream'),
        size=len(content),
        is_supplementary=True,
    )
    if not contribution.proof_filename:
        contribution.proof_filename = stored
        contribution.proof_original_name = proof.original_name
        contribution.proof_mime = proof.mime
        contribution.proof_size = proof.size
    db.session.add(proof)
    db.session.add(KonstriksyonStatusHistory(
        contribution_id=contribution.id, event='proof_supplementary',
        from_status=contribution.status, to_status=contribution.status,
        actor_name=actor, note=f'Prèv konplemantè: {proof.original_name or stored}',
    ))
    db.session.commit()
    enqueue_admin_alert(contribution, ALERT_PROOF_SUPPLEMENTARY)
    enqueue_contributor_alert(contribution, ALERT_SUBMISSION_UPDATE)
    return proof, None


# ═══════════════════════════ submission ═══════════════════════════
def _generate_reference():
    for _ in range(20):
        ref = 'KONTRIB-' + secrets.token_hex(3).upper()
        exists = KonstriksyonContribution.query.filter_by(reference=ref).first()
        if not exists:
            return ref
    return 'KONTRIB-' + uuid.uuid4().hex[:10].upper()


def submit_contribution(data, proof_file=None, ip=None):
    """Validate + persist a contribution and fire notifications.

    Returns (contribution, errors). ``contribution`` is None on validation
    failure. DB write happens BEFORE any notification is attempted (spec §8).
    """
    cleaned, errors = validate_contribution(data)
    proof_ext = proof_content = None
    if proof_file is not None and getattr(proof_file, 'filename', ''):
        proof_ext, proof_content, proof_err = validate_proof_file(proof_file)
        if proof_err:
            errors.append(proof_err)
    if errors:
        return None, errors

    is_work = cleaned['contribution_type'] == CONTRIB_TYPE_WORK
    status = STATUS_WORK_PENDING if is_work else STATUS_PENDING
    contribution = KonstriksyonContribution(
        reference=_generate_reference(),
        first_name=cleaned['first_name'],
        last_name=cleaned['last_name'],
        phone=cleaned['phone'],
        contribution_type=cleaned['contribution_type'],
        amount=cleaned['amount'],
        currency=cleaned['currency'],
        payment_method=cleaned['payment_method'],
        work_skill=cleaned['work_skill'],
        work_availability=cleaned['work_availability'],
        description=cleaned['description'],
        status=status,
        is_test=_detect_test(cleaned['first_name'], cleaned['last_name'],
                             cleaned['description']),
        ip_hash=_hash_ip(ip),
    )
    db.session.add(contribution)
    db.session.flush()

    if proof_content is not None:
        stored = _store_proof_bytes(proof_ext, proof_content)
        contribution.proof_filename = stored
        contribution.proof_original_name = _clean(getattr(proof_file, 'filename', ''), 255)
        contribution.proof_mime = PROOF_MIME.get(proof_ext, 'application/octet-stream')
        contribution.proof_size = len(proof_content)
        db.session.add(KonstriksyonProofFile(
            contribution_id=contribution.id,
            stored_name=stored,
            original_name=contribution.proof_original_name,
            mime=contribution.proof_mime,
            size=contribution.proof_size,
            is_supplementary=False,
        ))

    db.session.add(KonstriksyonStatusHistory(
        contribution_id=contribution.id, event='submitted',
        from_status=None, to_status=status,
        actor_name=contribution.full_name,
        note='Soumis pa kontribitè a',
    ))
    db.session.commit()

    # ── After commit: queue notifications (never lose a submission) ──
    try:
        if is_work:
            enqueue_admin_alert(contribution, ALERT_NEW_WORK)
        else:
            enqueue_admin_alert(contribution, ALERT_NEW_FINANCIAL)
            if contribution.proof_filename:
                enqueue_admin_alert(contribution, ALERT_PROOF)
        enqueue_contributor_alert(contribution, ALERT_CONTRIB_RECEIVED)
    except Exception as exc:
        logger.warning('konstriksyon notification enqueue failed: %s', exc)

    return contribution, []


# ═══════════════════════════ admin workflow ═══════════════════════════
def _admin_identity(admin_user):
    if not admin_user:
        return None, 'Administratè'
    uid = getattr(admin_user, 'id', None)
    name = (getattr(admin_user, 'name', None)
            or getattr(admin_user, 'pseudo', None)
            or getattr(admin_user, 'whatsapp', None) or f'admin#{uid}')
    return uid, str(name)[:255]


def confirm_contribution(contribution_id, admin_user, note=None):
    """Atomically confirm a pending contribution (idempotent).

    Returns (ok, message, contribution).
    """
    admin_id, admin_name = _admin_identity(admin_user)
    note = _clean_multiline(note, 2000) or None
    contrib = db.session.get(KonstriksyonContribution, contribution_id)
    if not contrib:
        return False, 'Dosye a pa egziste.', None

    is_work = contrib.is_work
    expected_from = STATUS_WORK_PENDING if is_work else STATUS_PENDING
    target = STATUS_WORK_CONFIRMED if is_work else STATUS_CONFIRMED

    # Idempotence: already confirmed → return success without side effects.
    if contrib.status == target:
        return True, 'Kontribisyon an deja konfime (idantifikasyon idempotan).', contrib
    if contrib.status != expected_from:
        return False, f'Pa ka konfime yon dosye ki nan estati {contrib.status}.', contrib

    now = datetime.utcnow()
    token = None
    if not is_work:
        token = secrets.token_urlsafe(32)
        while KonstriksyonContribution.query.filter_by(recognition_token=token).first():
            token = secrets.token_urlsafe(32)

    try:
        values = {
            'status': target,
            'confirmed_at': now,
            'confirmed_by_id': admin_id,
            'confirmed_by_name': admin_name,
            'updated_at': now,
        }
        if note:
            values['admin_note'] = note
        if token:
            values['recognition_token'] = token
            values['recognition_active'] = True
        # Conditional UPDATE = atomic compare-and-set → no double confirmation
        # even with concurrent admin clicks / multiple gunicorn workers.
        updated = (db.session.query(KonstriksyonContribution)
                   .filter(KonstriksyonContribution.id == contrib.id,
                           KonstriksyonContribution.status == expected_from)
                   .update(values, synchronize_session=False))
        if updated != 1:
            db.session.rollback()
            db.session.refresh(contrib)
            if contrib.status == target:
                return True, 'Kontribisyon an deja konfime (idantifikasyon idempotan).', contrib
            return False, 'Estati a chanje pa yon lòt operasyon. Tanpri rechaje paj la.', contrib
        db.session.add(KonstriksyonStatusHistory(
            contribution_id=contrib.id, event='confirmed',
            from_status=expected_from, to_status=target,
            actor_id=admin_id, actor_name=admin_name,
            note=note or 'Konfime pa administratè a',
        ))
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        logger.error('confirm_contribution failed: %s', exc)
        return False, 'Erè baz done a. Tanpri eseye ankò.', None

    db.session.refresh(contrib)
    # Post-commit notifications (durable outbox → never blocks/loses)
    try:
        if is_work:
            enqueue_contributor_alert(contrib, ALERT_WORK_CONFIRMED)
        else:
            enqueue_contributor_alert(contrib, ALERT_CONTRIB_CONFIRMED)
        enqueue_admin_alert(contrib, ALERT_SUBMISSION_UPDATE)
    except Exception as exc:
        logger.warning('confirm notifications enqueue failed: %s', exc)
    return True, 'Kontribisyon an konfime.', contrib


def reject_contribution(contribution_id, admin_user, note=None):
    """Atomically reject a pending contribution (idempotent)."""
    admin_id, admin_name = _admin_identity(admin_user)
    note = _clean_multiline(note, 2000) or None
    contrib = db.session.get(KonstriksyonContribution, contribution_id)
    if not contrib:
        return False, 'Dosye a pa egziste.', None

    expected_from = STATUS_WORK_PENDING if contrib.is_work else STATUS_PENDING
    if contrib.status == STATUS_REJECTED:
        return True, 'Kontribisyon an deja rejte.', contrib
    if contrib.status != expected_from:
        return False, f'Pa ka rejte yon dosye ki nan estati {contrib.status}.', contrib

    now = datetime.utcnow()
    try:
        values = {
            'status': STATUS_REJECTED,
            'rejected_at': now,
            'rejected_by_id': admin_id,
            'recognition_active': False,
            'updated_at': now,
        }
        if note:
            values['admin_note'] = note
        updated = (db.session.query(KonstriksyonContribution)
                   .filter(KonstriksyonContribution.id == contrib.id,
                           KonstriksyonContribution.status == expected_from)
                   .update(values, synchronize_session=False))
        if updated != 1:
            db.session.rollback()
            db.session.refresh(contrib)
            if contrib.status == STATUS_REJECTED:
                return True, 'Kontribisyon an deja rejte.', contrib
            return False, 'Estati a chanje pa yon lòt operasyon. Tanpri rechaje paj la.', contrib
        db.session.add(KonstriksyonStatusHistory(
            contribution_id=contrib.id, event='rejected',
            from_status=expected_from, to_status=STATUS_REJECTED,
            actor_id=admin_id, actor_name=admin_name,
            note=note or 'Rejte pa administratè a',
        ))
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        logger.error('reject_contribution failed: %s', exc)
        return False, 'Erè baz done a. Tanpri eseye ankò.', None

    db.session.refresh(contrib)
    try:
        enqueue_contributor_alert(contrib, ALERT_CONTRIB_REJECTED)
        enqueue_admin_alert(contrib, ALERT_SUBMISSION_UPDATE)
    except Exception as exc:
        logger.warning('reject notifications enqueue failed: %s', exc)
    return True, 'Kontribisyon an rejte.', contrib


def add_admin_note(contribution_id, admin_user, note):
    """Add an administrative note + mark it in the history."""
    note = _clean_multiline(note, 2000)
    if not note:
        return False, 'Nòt la vid.'
    contrib = db.session.get(KonstriksyonContribution, contribution_id)
    if not contrib:
        return False, 'Dosye a pa egziste.'
    admin_id, admin_name = _admin_identity(admin_user)
    contrib.admin_note = note
    db.session.add(KonstriksyonStatusHistory(
        contribution_id=contrib.id, event='admin_note',
        from_status=contrib.status, to_status=contrib.status,
        actor_id=admin_id, actor_name=admin_name, note=note,
    ))
    db.session.commit()
    return True, 'Nòt administratif anrejistre.'


# ═══════════════════════════ public data ═══════════════════════════
def get_by_token(token):
    """Resolve an active personal recognition link. Never leaks on bad token."""
    if not token or len(token) < 20:
        return None
    return (KonstriksyonContribution.query
            .filter_by(recognition_token=token, recognition_active=True,
                       status=STATUS_CONFIRMED, is_test=False)
            .first())


def public_stats():
    """Counters — strictly confirmed, non-test rows; HTG and USD never mixed."""
    base = KonstriksyonContribution.query.filter(
        KonstriksyonContribution.is_test.is_(False))
    confirmed_money = base.filter(
        KonstriksyonContribution.status == STATUS_CONFIRMED,
        KonstriksyonContribution.contribution_type.in_(FINANCIAL_TYPES))
    htg_total = (db.session.query(func.coalesce(func.sum(KonstriksyonContribution.amount), 0))
                 .filter(KonstriksyonContribution.is_test.is_(False),
                         KonstriksyonContribution.status == STATUS_CONFIRMED,
                         KonstriksyonContribution.contribution_type == CONTRIB_TYPE_HTG)
                 .scalar())
    usd_total = (db.session.query(func.coalesce(func.sum(KonstriksyonContribution.amount), 0))
                 .filter(KonstriksyonContribution.is_test.is_(False),
                         KonstriksyonContribution.status == STATUS_CONFIRMED,
                         KonstriksyonContribution.contribution_type == CONTRIB_TYPE_USD)
                 .scalar())
    work_done = (base.filter(KonstriksyonContribution.status == STATUS_WORK_CONFIRMED).count())
    names_on_stela = confirmed_money.count()
    return {
        'financial_contributors': names_on_stela,
        'total_htg': float(htg_total or 0),
        'total_usd': float(usd_total or 0),
        'work_days_completed': work_done,
        'stela_names': names_on_stela,
    }


def stela_names(page=1, per_page=30):
    """Paginated list of confirmed financial contributors (non-test)."""
    page = max(1, int(page or 1))
    per_page = max(1, min(100, int(per_page or 30)))
    q = (KonstriksyonContribution.query
         .filter(KonstriksyonContribution.is_test.is_(False),
                 KonstriksyonContribution.status == STATUS_CONFIRMED,
                 KonstriksyonContribution.contribution_type.in_(FINANCIAL_TYPES))
         .order_by(KonstriksyonContribution.confirmed_at.asc(),
                   KonstriksyonContribution.created_at.asc()))
    total = q.count()
    items = q.offset((page - 1) * per_page).limit(per_page).all()
    return {
        'items': items,
        'page': page,
        'per_page': per_page,
        'total': total,
        'pages': max(1, (total + per_page - 1) // per_page),
        'has_prev': page > 1,
        'has_next': page * per_page < total,
    }


def recognition_url(token, external=True):
    try:
        from flask import url_for
        return url_for('konstriksyon.reconnaissance', token=token, _external=external)
    except Exception:
        return f'/events/{SLUG}/reconnaissance/{token}'


def public_event_url(external=True):
    try:
        from flask import url_for
        return url_for('konstriksyon.index', _external=external)
    except Exception:
        return f'/events/{SLUG}'


# ═══════════════════════════ WhatsApp outbox ═══════════════════════════
def _fmt_amount(contrib):
    if contrib.amount is None:
        return ''
    cur = contrib.effective_currency or ''
    try:
        a = float(contrib.amount)
        if a == int(a):
            s = f'{int(a):,}'.replace(',', '.')
        else:
            s = f'{a:,.2f}'.replace(',', ' ').replace('.', ',')
    except Exception:
        s = str(contrib.amount)
    return f'{s} {cur}'.strip()


def _fmt_dt(dt):
    if not dt:
        return ''
    try:
        return dt.strftime('%d/%m/%Y %H:%M')
    except Exception:
        return str(dt)


def _payment_label(key):
    return (PAYMENT_METHODS.get(key) or {}).get('label') or (key or '—')


def build_admin_alert_message(contrib, event_type):
    """Creole WhatsApp alert body for the administrator (spec §8)."""
    ref = contrib.reference
    name_line = f"Non: {contrib.first_name}   Siyati: {contrib.last_name}"
    if event_type == ALERT_NEW_FINANCIAL:
        lines = [
            '🔔 NOUVELLE CONTRIBUTION',
            'Événement : KONSTRIKSYON TANP LAN',
            name_line,
            f'Montant : {_fmt_amount(contrib)}',
            f'Moyen de paiement : {_payment_label(contrib.payment_method)}',
            f'Statut : {contrib.status}',
            f'Identifiant : {ref}',
            f'Date : {_fmt_dt(contrib.created_at)}',
            '',
            'Une nouvelle contribution attend votre vérification.',
        ]
    elif event_type == ALERT_NEW_WORK:
        avail = contrib.work_availability.strftime('%d/%m/%Y') if contrib.work_availability else '—'
        lines = [
            '🔔 NOUVELLE PROPOSITION DE JOURNÉE DE TRAVAIL',
            'Événement : KONSTRIKSYON TANP LAN',
            name_line,
            f'Métier / compétence : {contrib.work_skill or "—"}',
            f'Disponibilité : {avail}',
            f'Téléphone : {contrib.phone}',
            f'Statut : {contrib.status}',
            f'Identifiant : {ref}',
            f'Date : {_fmt_dt(contrib.created_at)}',
            '',
            'Une proposition de journée de travail attend votre vérification.',
        ]
    elif event_type == ALERT_PROOF:
        fname = contrib.proof_original_name or contrib.proof_filename or 'preuve'
        lines = [
            '📎 NOUVELLE PREUVE DE PAIEMENT',
            'Événement : KONSTRIKSYON TANP LAN',
            name_line,
            f'Montant : {_fmt_amount(contrib)}',
            f'Moyen de paiement : {_payment_label(contrib.payment_method)}',
            f'Fichier : {fname}',
            f'Statut : {contrib.status}',
            f'Identifiant : {ref}',
            f'Date : {_fmt_dt(contrib.created_at)}',
            '',
            'Une preuve de paiement attend votre vérification.',
        ]
    elif event_type == ALERT_PROOF_SUPPLEMENTARY:
        lines = [
            '📎 PREUVE COMPLÉMENTAIRE',
            'Événement : KONSTRIKSYON TANP LAN',
            name_line,
            f'Identifiant : {ref}',
            f'Statut : {contrib.status}',
            f'Date : {_fmt_dt(datetime.utcnow())}',
            '',
            'Une nouvelle preuve complémentaire a été jointe au dossier.',
        ]
    else:  # ALERT_SUBMISSION_UPDATE
        lines = [
            '🔄 MISE À JOUR DE SOUMISSION',
            'Événement : KONSTRIKSYON TANP LAN',
            name_line,
            f'Identifiant : {ref}',
            f'Statut : {contrib.status}',
            f'Date : {_fmt_dt(datetime.utcnow())}',
            '',
            'Une soumission a été mise à jour.',
        ]
    lines.append(f'Lien administratif sécurisé : {_admin_dossier_url(contrib)}')
    return '\n'.join(lines)


def _admin_dossier_url(contrib):
    try:
        from flask import url_for
        return url_for('admin_konstriksyon.detail', contribution_id=contrib.id,
                       _external=True)
    except Exception:
        return f'/admin/events/konstriksyon/dossier/{contrib.id}'


def build_contributor_message(contrib, event_type):
    """Creole WhatsApp message for the contributor (spec §15)."""
    name = contrib.first_name or ''
    if event_type == ALERT_CONTRIB_RECEIVED:
        if contrib.is_work:
            return (
                f'Bonjou {name}, nou byen resevwa pwopozisyon jounen travay ou pou '
                f'KONSTRIKSYON TANP LAN (Referans: {contrib.reference}).\n'
                f'Estati: {contrib.status}. Yon administratè ap verifye li epi '
                f'kontakte w. Mèsi anpil!')
        return (
            f'Bonjou {name}, nou byen resevwa kontribisyon ou pou KONSTRIKSYON TANP LAN '
            f'(Referans: {contrib.reference}, Montan: {_fmt_amount(contrib)}).\n'
            f'Estati: {contrib.status}. Kontribisyon w ap verifye pa yon administratè. '
            f'Mèsi anpil!')
    if event_type == ALERT_CONTRIB_CONFIRMED:
        url = recognition_url(contrib.recognition_token) if contrib.recognition_token else ''
        return (
            f'🎉 {RECOGNITION_MESSAGE}\n'
            f'Referans: {contrib.reference}\n'
            f'Lien personnel: {url}\n'
            f'Stèle de reconnaissance: {public_event_url()}/stele')
    if event_type == ALERT_CONTRIB_REJECTED:
        return (
            f'Bonjou {name}, apre verifikasyon, kontribisyon w pou KONSTRIKSYON TANP LAN '
            f'(Referans: {contrib.reference}) pa t kapab konfime pou kounye a. '
            f'Tanpri kontakte administrasyon an pou plis detay.')
    if event_type == ALERT_WORK_CONFIRMED:
        return (
            f'✅ Mèsi {name}! Jounen travay ou pou KONSTRIKSYON TANP LAN '
            f'(Referans: {contrib.reference}) konfime. Nou remèsye w pou patisipasyon w.')
    return ''


def _admin_phone():
    return _digits(ADMIN_WHATSAPP) or '50942882076'


def _enqueue_outbox(contrib, event_type, phone, message, dedupe_suffix):
    """Insert one durable outbox row (idempotent on dedupe_key)."""
    dedupe_key = f'{event_type}:{contrib.id}:{dedupe_suffix}'[:140]
    existing = KonstriksyonAlertOutbox.query.filter_by(dedupe_key=dedupe_key).first()
    if existing:
        return existing, False
    row = KonstriksyonAlertOutbox(
        contribution_id=contrib.id,
        event_type=event_type,
        dedupe_key=dedupe_key,
        phone=phone,
        message=message,
        status='pending',
        attempts=0,
    )
    db.session.add(row)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        existing = KonstriksyonAlertOutbox.query.filter_by(dedupe_key=dedupe_key).first()
        return existing, False
    return row, True


_ALERT_TO_INAPP_TYPE = {
    ALERT_NEW_FINANCIAL: 'admin_konstriksyon_submission',
    ALERT_NEW_WORK: 'admin_konstriksyon_work',
    ALERT_PROOF: 'admin_konstriksyon_proof',
    ALERT_PROOF_SUPPLEMENTARY: 'admin_konstriksyon_proof',
    ALERT_SUBMISSION_UPDATE: 'admin_konstriksyon_update',
}


def enqueue_admin_alert(contrib, event_type):
    """Persist the admin notification (in-app + WhatsApp outbox), then dispatch.

    Always writes the outbox row in its own transaction first, so a provider
    outage can never lose the notification. Delivery is attempted in a
    background daemon thread with the app context; failures leave the row
    ``pending`` for the retry sweep.
    """
    # 1) In-app admin notification (persisted by NotificationHub)
    try:
        notify_admins_in_app(contrib, _ALERT_TO_INAPP_TYPE.get(
            event_type, 'admin_konstriksyon_update'),
            context={'event_type': event_type, 'whatsapp': build_admin_alert_message(contrib, event_type)})
    except Exception as exc:
        logger.warning('konstriksyon in-app alert failed: %s', exc)
    # 2) Durable WhatsApp outbox row + async delivery
    message = build_admin_alert_message(contrib, event_type)
    row, created = _enqueue_outbox(contrib, event_type, '+' + _admin_phone(),
                                   message, 'admin')
    if created:
        _dispatch_async(row.id)
    return row


def enqueue_contributor_alert(contrib, event_type):
    message = build_contributor_message(contrib, event_type)
    if not message:
        return None
    phone = '+' + _digits(contrib.phone)
    if len(_digits(contrib.phone)) < 7:
        return None
    row, created = _enqueue_outbox(contrib, event_type, phone, message, 'contrib')
    if created:
        _dispatch_async(row.id)
    return row


def _dispatch_async(outbox_id):
    """Fire-and-forget delivery attempt (never blocks the HTTP response)."""
    try:
        app_obj = current_app._get_current_object()
    except Exception:
        app_obj = None
    if app_obj is None:
        return
    t = threading.Thread(target=_deliver_with_context, args=(app_obj, outbox_id),
                         daemon=True)
    t.start()


def _deliver_with_context(app_obj, outbox_id):
    try:
        with app_obj.app_context():
            deliver_alert(outbox_id)
    except Exception as exc:
        logger.warning('konstriksyon outbox delivery thread failed: %s', exc)


def deliver_alert(outbox_id):
    """Attempt one delivery for an outbox row. Returns 'sent', 'failed' or 'skip'.

    Uses ONLY the existing WhatsApp provider chain
    (``notification_service._send_whatsapp_alert``). An HTTP 2xx from the
    provider is recorded as "accepted by provider", NOT as proof of human
    delivery — see ``status_note`` below.
    """
    row = db.session.get(KonstriksyonAlertOutbox, outbox_id)
    if not row:
        return 'skip'
    if row.status == 'sent':
        return 'skip'
    # Retry guard: stop after 4 attempts for good (row stays visible as failed)
    if row.attempts >= 4:
        if row.status != 'failed':
            row.status = 'failed'
            row.last_error = (row.last_error or 'max attempts reached')[:500]
            db.session.commit()
        return 'failed'

    from app.services import notification_service as ns
    digits = _digits(row.phone)
    if not digits:
        row.attempts += 1
        row.status = 'failed'
        row.last_error = 'invalid destination number'
        row.last_attempt_at = datetime.utcnow()
        db.session.commit()
        return 'failed'

    is_admin_target = digits.endswith(_admin_phone())
    row.attempts += 1
    row.last_attempt_at = datetime.utcnow()
    db.session.commit()

    provider = None
    err = None
    try:
        provider = ns._send_whatsapp_alert(
            row.message, phone=digits, allow_callmebot=is_admin_target)
    except Exception as exc:
        err = ns._redact_secrets(exc)
        provider = None

    if provider:
        row.status = 'sent'
        row.provider = provider
        row.sent_at = datetime.utcnow()
        row.last_error = None
    else:
        row.status = 'pending' if row.attempts < 4 else 'failed'
        row.last_error = (str(err) if err else
                          'no WhatsApp provider configured or all providers rejected')[:500]
    try:
        db.session.commit()
    except Exception as exc:
        logger.warning('konstriksyon outbox commit failed: %s', exc)
        db.session.rollback()
    return 'sent' if provider else 'failed'


def retry_pending_alerts(limit=10):
    """Retry pending outbox rows (called by admin dashboard refresh + CLI)."""
    rows = (KonstriksyonAlertOutbox.query
            .filter(KonstriksyonAlertOutbox.status == 'pending',
                    KonstriksyonAlertOutbox.attempts < 4)
            .order_by(KonstriksyonAlertOutbox.created_at.asc())
            .limit(max(1, int(limit)))
            .all())
    results = {'sent': 0, 'failed': 0}
    for row in rows:
        try:
            res = deliver_alert(row.id)
            if res == 'sent':
                results['sent'] += 1
            else:
                results['failed'] += 1
        except Exception as exc:
            logger.warning('retry_pending_alerts row %s: %s', row.id, exc)
    return results


def whatsapp_configured():
    try:
        from app.services.notification_service import whatsapp_alert_status
        status = whatsapp_alert_status()
        return bool(status.get('providers')), status
    except Exception:
        return False, {}


# ═══════════════════════════ in-app admin notifications ═══════════════════════════
def notify_admins_in_app(contrib, notification_type, context=None, url=None):
    """Create one persisted Notification row per active admin user.

    Reuses the existing NotificationHub (auto real-time + push). The admin
    notification centre and the KONSTRIKSYON admin page both surface these
    rows; they carry reference, contributor, amount, type, date, status and a
    direct link to the dossier.
    """
    try:
        from app.models.user import User
        from app.services.notification_hub import NotificationHub
    except Exception as exc:
        logger.debug('NotificationHub unavailable: %s', exc)
        return 0
    try:
        admins = User.query.filter_by(is_admin=True).all()
    except Exception:
        admins = []
    if not admins:
        return 0
    ctx = {
        'reference': contrib.reference,
        'contributor': contrib.full_name,
        'amount': _fmt_amount(contrib) or '—',
        'contribution_type': contrib.contribution_type,
        'status': contrib.status,
        'when': _fmt_dt(datetime.utcnow()),
        'url': url or _admin_dossier_url(contrib),
    }
    if context:
        ctx.update(context)
    created = 0
    for admin in admins:
        if not getattr(admin, 'id', None):
            continue
        if not getattr(admin, 'is_active', True):
            continue
        try:
            notif = NotificationHub.create(
                recipient_id=admin.id,
                notification_type=notification_type,
                context=ctx,
                actor_name=contrib.full_name,
                title=None,
                icon='🏗️',
                url=ctx['url'],
                category='admin',
                priority='high',
                entity_type='konstriksyon_contribution',
                entity_id=contrib.reference,
                aggregate=False,
                push=False,
                realtime=True,
                force=True,
            )
            if notif is not None:
                created += 1
        except Exception as exc:
            logger.warning('konstriksyon in-app admin notification failed: %s', exc)
    return created


def admin_notifications_for(admin_user, limit=20):
    """Unread + recent KONSTRIKSYON admin notifications for one admin user."""
    try:
        from app.models.notification import Notification
        if not admin_user or not getattr(admin_user, 'id', None):
            return [], 0
        q = (Notification.query
             .filter(Notification.recipient_id == admin_user.id,
                     Notification.type.in_((
                         'admin_konstriksyon_submission',
                         'admin_konstriksyon_work',
                         'admin_konstriksyon_proof',
                         'admin_konstriksyon_update',
                     )))
             .order_by(Notification.created_at.desc()))
        rows = q.limit(limit).all()
        unread = (Notification.query
                  .filter(Notification.recipient_id == admin_user.id,
                          Notification.type.in_((
                              'admin_konstriksyon_submission',
                              'admin_konstriksyon_work',
                              'admin_konstriksyon_proof',
                              'admin_konstriksyon_update',
                          )),
                          Notification.is_read.is_(False))
                  .count())
        return rows, unread
    except Exception:
        return [], 0


def mark_admin_notification_read(admin_user, notification_id):
    try:
        from app.models.notification import Notification
        notif = db.session.get(Notification, notification_id)
        if not notif or notif.recipient_id != getattr(admin_user, 'id', None):
            return False
        notif.mark_read()
        db.session.commit()
        return True
    except Exception:
        db.session.rollback()
        return False


# ═══════════════════════════ admin listing / exports ═══════════════════════════
def admin_query(filters=None):
    """Build filtered query for the admin dashboard."""
    filters = filters or {}
    q = KonstriksyonContribution.query
    kw = (filters.get('q') or '').strip()
    if kw:
        like = f'%{kw}%'
        q = q.filter(db.or_(
            KonstriksyonContribution.reference.ilike(like),
            KonstriksyonContribution.first_name.ilike(like),
            KonstriksyonContribution.last_name.ilike(like),
            (KonstriksyonContribution.first_name + ' ' + KonstriksyonContribution.last_name).ilike(like),
        ))
    if filters.get('status'):
        q = q.filter(KonstriksyonContribution.status == filters['status'])
    if filters.get('currency'):
        q = q.filter(KonstriksyonContribution.currency == filters['currency'])
    if filters.get('method'):
        q = q.filter(KonstriksyonContribution.payment_method == filters['method'])
    if filters.get('type'):
        q = q.filter(KonstriksyonContribution.contribution_type == filters['type'])
    date_from = _parse_date(filters.get('date_from'))
    if date_from:
        q = q.filter(KonstriksyonContribution.created_at >= datetime.combine(date_from, datetime.min.time()))
    date_to = _parse_date(filters.get('date_to'))
    if date_to:
        end = datetime.combine(date_to, datetime.max.time())
        q = q.filter(KonstriksyonContribution.created_at <= end)
    return q.order_by(KonstriksyonContribution.created_at.desc())


def admin_counts():
    rows = (db.session.query(KonstriksyonContribution.status, func.count(KonstriksyonContribution.id))
            .group_by(KonstriksyonContribution.status).all())
    counts = {s: 0 for s in ALL_STATUSES}
    for status, n in rows:
        counts[status] = int(n or 0)
    counts['TOTAL'] = sum(v for k, v in counts.items() if k != 'TOTAL')
    return counts


EXPORT_HEADERS = [
    'Referans', 'Non', 'Siyati', 'Telefon', 'Tip', 'Montan', 'Devise',
    'Mwayen Peman', 'Statut', 'Dat soumèt', 'Dat konfimasyon',
    'Admin validatè', 'Note administratif', 'Test',
]


def export_rows(contribs):
    out = []
    for c in contribs:
        out.append([
            c.reference, c.first_name, c.last_name, c.phone,
            c.contribution_type,
            (float(c.amount) if c.amount is not None else ''),
            c.effective_currency or '',
            _payment_label(c.payment_method) if c.payment_method else '',
            c.status,
            _fmt_dt(c.created_at),
            _fmt_dt(c.confirmed_at),
            c.confirmed_by_name or '',
            c.admin_note or '',
            'WI' if c.is_test else '',
        ])
    return out


def export_excel(contribs):
    """Return (BytesIO, mimetype, filename). Falls back to CSV if openpyxl missing."""
    rows = export_rows(contribs)
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill, Alignment
        wb = Workbook()
        ws = wb.active
        ws.title = 'Kontribisyon'
        ws.append(EXPORT_HEADERS)
        for cell in ws[1]:
            cell.font = Font(bold=True, color='FFFFFF')
            cell.fill = PatternFill('solid', fgColor='1E3A8A')
            cell.alignment = Alignment(horizontal='center')
        for r in rows:
            ws.append(r)
        widths = [16, 16, 18, 16, 14, 12, 8, 16, 16, 18, 18, 20, 30, 6]
        for i, w in enumerate(widths, 1):
            ws.column_dimensions[ws.cell(row=1, column=i).column_letter].width = w
        ws.freeze_panes = 'A2'
        bio = io.BytesIO()
        wb.save(bio)
        bio.seek(0)
        return bio, 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', \
            f'konstriksyon-tanp-lan-{datetime.utcnow().strftime("%Y%m%d-%H%M")}.xlsx'
    except Exception as exc:
        logger.warning('Excel export fallback to CSV: %s', exc)
        import csv
        sio = io.StringIO()
        w = csv.writer(sio)
        w.writerow(EXPORT_HEADERS)
        w.writerows(rows)
        bio = io.BytesIO(('\ufeff' + sio.getvalue()).encode('utf-8'))
        return bio, 'text/csv; charset=utf-8', \
            f'konstriksyon-tanp-lan-{datetime.utcnow().strftime("%Y%m%d-%H%M")}.csv'


def export_pdf(contribs):
    """Return (BytesIO, mimetype, filename). Falls back to printable HTML."""
    rows = export_rows(contribs)
    try:
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import A4, landscape
        from reportlab.lib.styles import getSampleStyleSheet
        from reportlab.lib.units import mm
        from reportlab.platypus import (SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle)
        bio = io.BytesIO()
        doc = SimpleDocTemplate(bio, pagesize=landscape(A4),
                                leftMargin=10 * mm, rightMargin=10 * mm,
                                topMargin=10 * mm, bottomMargin=10 * mm,
                                title='KONSTRIKSYON TANP LAN — Kontribisyon')
        styles = getSampleStyleSheet()
        story = [Paragraph('KONSTRIKSYON TANP LAN — Lis Kontribisyon yo', styles['Title']),
                 Paragraph(
                     f'Konstriksyon Tanp lan · {len(rows)} dosye · '
                     f'{datetime.utcnow().strftime("%d/%m/%Y %H:%M")} UTC',
                     styles['Normal']), Spacer(1, 6 * mm)]
        data = [EXPORT_HEADERS] + [[str(c) for c in r] for r in rows]
        table = Table(data, repeatRows=1)
        table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#1E3A8A')),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('FONTSIZE', (0, 0), (-1, -1), 7),
            ('GRID', (0, 0), (-1, -1), 0.3, colors.HexColor('#CBD5E1')),
            ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#F1F5F9')]),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ]))
        story.append(table)
        doc.build(story)
        bio.seek(0)
        return bio, 'application/pdf', \
            f'konstriksyon-tanp-lan-{datetime.utcnow().strftime("%Y%m%d-%H%M")}.pdf'
    except Exception as exc:
        logger.warning('PDF export fallback to HTML: %s', exc)
        html = ['<!doctype html><html><head><meta charset="utf-8"><title>Kontribisyon</title>',
                '<style>body{font-family:Arial,sans-serif;font-size:11px}table{border-collapse:collapse}'
                'th,td{border:1px solid #999;padding:4px 6px}th{background:#1e3a8a;color:#fff}</style>',
                '</head><body><h2>KONSTRIKSYON TANP LAN — Kontribisyon</h2><table><tr>']
        html += [f'<th>{h}</th>' for h in EXPORT_HEADERS] + ['</tr>']
        for r in rows:
            html.append('<tr>' + ''.join(f'<td>{c}</td>' for c in r) + '</tr>')
        html.append('</table></body></html>')
        bio = io.BytesIO(''.join(html).encode('utf-8'))
        return bio, 'text/html; charset=utf-8', \
            f'konstriksyon-tanp-lan-{datetime.utcnow().strftime("%Y%m%d-%H%M")}.html'


def delete_test_contribution(contribution_id):
    """Remove a flagged TEST submission + its private proofs (audit preserved).

    Only rows with ``is_test=True`` can be deleted — real contributions are
    never touched. History rows / outbox rows cascade.
    """
    contrib = db.session.get(KonstriksyonContribution, contribution_id)
    if not contrib:
        return False, 'Dosye a pa egziste.'
    if not contrib.is_test:
        return False, 'Ou pa ka efase yon kontribisyon reyèl. Sèlman done TEST ka efase.'
    files = [p.stored_name for p in contrib.proofs] + [contrib.proof_filename]
    try:
        db.session.delete(contrib)
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        return False, f'Erè efasman: {exc}'
    for name in set(f for f in files if f):
        try:
            os.remove(os.path.join(proof_dir(), os.path.basename(name)))
        except Exception:
            pass
    return True, 'Done TEST la efase.'
