"""
KONSTRIKSYON TANP LAN — routes (EVÈNMAN module integration).

Navigation stays:  APPLICATION → EVÈNMAN → KONSTRIKSYON TANP LAN
Public URL:        /events/konstriksyon-tanp-lan
Admin URL:         /admin/events/konstriksyon

The section lives under the existing EVÈNMAN blueprint family; no second
EVÈNMAN module and no second admin dashboard is created (admin pages reuse
the existing admin layout + notification centre).
"""
import logging
from datetime import datetime
from decimal import Decimal

from flask import (Blueprint, abort, flash, jsonify, redirect, render_template,
                   request, send_file, session, url_for)
from flask_login import current_user, login_required

from app import db, limiter
from app.models.konstriksyon import (
    ALL_CONTRIB_TYPES, ALL_STATUSES,
    CONTRIB_TYPE_HTG, CONTRIB_TYPE_USD, CONTRIB_TYPE_WORK,
    STATUS_CONFIRMED, STATUS_PENDING, STATUS_REJECTED,
    STATUS_WORK_CONFIRMED, STATUS_WORK_PENDING,
    KonstriksyonAlertOutbox, KonstriksyonContribution, KonstriksyonProofFile,
)
from app.services import konstriksyon_service as svc
from app.utils.security import admin_required

logger = logging.getLogger(__name__)

konstriksyon_bp = Blueprint('konstriksyon', __name__,
                            url_prefix='/events/' + svc.SLUG)
admin_konstriksyon_bp = Blueprint('admin_konstriksyon', __name__,
                                  url_prefix='/admin/events/konstriksyon')

SHARE_CHANNELS = {'whatsapp', 'facebook', 'messenger', 'link', 'copy'}
_SESSION_REFS_KEY = 'konstriksyon_refs'


def _remember_reference(reference):
    try:
        refs = list(session.get(_SESSION_REFS_KEY) or [])
        if reference not in refs:
            refs.insert(0, reference)
        session[_SESSION_REFS_KEY] = refs[:12]
    except Exception:
        pass


def _session_references():
    try:
        return list(session.get(_SESSION_REFS_KEY) or [])[:12]
    except Exception:
        return []


def _tracked_submissions():
    """Contributions the visitor can follow: session refs + (if logged in)
    contributions whose phone matches the account's WhatsApp number."""
    found = {}
    refs = _session_references()
    if refs:
        for c in (KonstriksyonContribution.query
                  .filter(KonstriksyonContribution.reference.in_(refs)).all()):
            found[c.id] = c
    try:
        if (current_user and getattr(current_user, 'is_authenticated', False)
                and getattr(current_user, 'whatsapp', None)):
            target_digits = svc._digits(current_user.whatsapp)
            if len(target_digits) >= 7:
                for c in (KonstriksyonContribution.query
                          .filter(KonstriksyonContribution.is_test.is_(False))
                          .order_by(KonstriksyonContribution.created_at.desc())
                          .limit(500).all()):
                    if svc._digits(c.phone) == target_digits:
                        found[c.id] = c
    except Exception:
        pass
    rows = list(found.values())
    rows.sort(key=lambda c: c.created_at or datetime.min, reverse=True)
    return rows


def _public_ctx():
    return {
        'slug': svc.SLUG,
        'project_name': svc.PROJECT_NAME,
        'project_title': svc.PROJECT_TITLE,
        'project_subtitle': svc.PROJECT_SUBTITLE,
        'principal_message': svc.PRINCIPAL_MESSAGE,
        'recognition_message': svc.RECOGNITION_MESSAGE,
        'facade_static': svc.FACADE_IMAGE_STATIC,
        'video_static': svc.VIDEO_STATIC,
        'payment_methods': svc.payment_methods_list(),
        'min_htg': float(svc.MIN_HTG),
        'min_usd': float(svc.MIN_USD),
        'proof_whatsapp_link': svc.PROOF_WHATSAPP_LINK,
        'proof_whatsapp_number': '+' + svc.PROOF_WHATSAPP_NUMBER,
        'proof_whatsapp_text': svc.PROOF_WHATSAPP_TEXT,
        'allowed_proof_exts': sorted(svc.PROOF_EXTENSIONS),
        'proof_max_mb': svc.PROOF_MAX_BYTES // (1024 * 1024),
        'transfer_whatsapp_link': svc.TRANSFER_WHATSAPP_LINK,
        'transfer_whatsapp_number': svc.TRANSFER_WHATSAPP_DISPLAY,
    }


# ═══════════════════════════ PUBLIC ═══════════════════════════
@konstriksyon_bp.route('/', methods=['GET'])
def index():
    stats = svc.public_stats()
    stela_preview = svc.stela_names(page=1, per_page=12)
    just_submitted = None
    ref = (request.args.get('submitted') or '').strip()
    if ref and ref in _session_references():
        just_submitted = KonstriksyonContribution.query.filter_by(reference=ref).first()
    return render_template(
        'events/konstriksyon/index.html',
        stats=stats,
        stela=stela_preview,
        tracked=_tracked_submissions(),
        just_submitted=just_submitted,
        share_url=svc.public_event_url(),
        canonical_url=svc.public_event_url(),
        og_title='KONSTRIKSYON TANP LAN — Ansanm pou nou konstwi kay Bondye a',
        og_description=svc.PRINCIPAL_MESSAGE,
        og_image=url_for('static', filename=svc.FACADE_IMAGE_STATIC, _external=True),
        **_public_ctx(),
    )


@konstriksyon_bp.route('/kontribye', methods=['POST'])
@limiter.limit('60 per hour')
def contribuer():
    form = request.form
    proof = request.files.get('proof')
    contrib, errors = svc.submit_contribution(form, proof_file=proof,
                                              ip=request.remote_addr)
    if errors or contrib is None:
        for e in (errors or ['Nou pa t kapab anrejistre kontribisyon an.']):
            flash(e, 'error')
        # Re-render the page with the error messages (keep the form context)
        return redirect(url_for('konstriksyon.index') + '#kontribye', code=302)
    _remember_reference(contrib.reference)
    if svc.is_transfer_method(contrib.payment_method):
        flash(f"Mèsi! Kontribisyon ou anrejistre. Referans: {contrib.reference}. "
              f"Ou pral redirije sou WhatsApp {svc.TRANSFER_WHATSAPP_DISPLAY} "
              f"pou fini transfè a epi voye prèv la.", 'success')
        return redirect(svc.transfer_whatsapp_link(contrib.payment_method, contrib))
    if contrib.is_work:
        flash(f"Mèsi! Pwopozisyon jounen travay ou anrejistre. Referans: {contrib.reference}. "
              f"Estati: {contrib.status}.", 'success')
    else:
        flash(f"Mèsi! Kontribisyon ou anrejistre ak estati {contrib.status}. "
              f"Referans: {contrib.reference}. Li ap verifye pa yon administratè.", 'success')
    return redirect(url_for('konstriksyon.index', submitted=contrib.reference) + '#swivi')


@konstriksyon_bp.route('/konstribisyon/<reference>/prev', methods=['POST'])
@limiter.limit('40 per hour')
def ajoute_preuve(reference):
    contrib = KonstriksyonContribution.query.filter_by(reference=reference).first_or_404()
    phone = svc._digits(request.form.get('phone') or '')
    if len(phone) < 7 or phone != svc._digits(contrib.phone):
        flash('Nimewo telefòn nan pa koresponn ak dosye sa a.', 'error')
        return redirect(url_for('konstriksyon.index') + '#swivi')
    proof = request.files.get('proof')
    row, error = svc.store_supplementary_proof(contrib, proof, actor=contrib.full_name)
    if error:
        flash(error, 'error')
    else:
        flash('Prèv peman an byen ajoute. Estati a pa chanje otomatikman — '
              'yon administratè dwe verifye li.', 'success')
    return redirect(url_for('konstriksyon.index') + '#swivi')


@konstriksyon_bp.route('/stele', methods=['GET'])
def stele():
    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 24, type=int)
    data = svc.stela_names(page=page, per_page=per_page)
    stats = svc.public_stats()
    return render_template(
        'events/konstriksyon/stele.html',
        stela=data, stats=stats,
        share_url=url_for('konstriksyon.stele', _external=True),
        canonical_url=url_for('konstriksyon.stele', _external=True),
        og_title='Stèl Rekonesans — Konstriksyon Tanp lan',
        og_description='MÈSI POU CHAK MOUN KI KONTRIBYE — ' + svc.PRINCIPAL_MESSAGE,
        og_image=url_for('static', filename=svc.FACADE_IMAGE_STATIC, _external=True),
        is_stele=True,
        **_public_ctx(),
    )


@konstriksyon_bp.route('/stele.json', methods=['GET'])
def stele_json():
    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 24, type=int)
    data = svc.stela_names(page=page, per_page=per_page)
    return jsonify({
        'stats': svc.public_stats(),
        'page': data['page'],
        'pages': data['pages'],
        'total': data['total'],
        'names': [{'name': c.display_name,
                   'confirmed_at': c.confirmed_at.isoformat() if c.confirmed_at else None}
                  for c in data['items']],
    })


@konstriksyon_bp.route('/reconnaissance/<token>', methods=['GET'])
def reconnaissance(token):
    contrib = svc.get_by_token(token)
    active_link = contrib is not None
    if contrib is None:
        # Unknown/inactive token: never reveal whether a record exists.
        return render_template(
            'events/konstriksyon/reconnaissance.html',
            contrib=None, active_link=False,
            og_title='Stèl Rekonesans — Konstriksyon Tanp lan',
            og_description=svc.PRINCIPAL_MESSAGE,
            og_image=url_for('static', filename=svc.FACADE_IMAGE_STATIC, _external=True),
            canonical_url=svc.public_event_url(),
            share_url=svc.public_event_url(),
            **_public_ctx()), 404
    stats = svc.public_stats()
    stela_preview = svc.stela_names(page=1, per_page=12)
    return render_template(
        'events/konstriksyon/reconnaissance.html',
        contrib=contrib, active_link=True,
        stats=stats, stela=stela_preview,
        share_url=url_for('konstriksyon.reconnaissance', token=token, _external=True),
        canonical_url=url_for('konstriksyon.reconnaissance', token=token, _external=True),
        og_title=f'Mèsi {contrib.first_name}! — Konstriksyon Tanp lan',
        og_description=svc.RECOGNITION_MESSAGE,
        og_image=url_for('static', filename=svc.FACADE_IMAGE_STATIC, _external=True),
        **_public_ctx(),
    )


@konstriksyon_bp.route('/shares', methods=['POST'])
def share():
    """Share counter stored in the existing ``event_shares`` table (no new
    analytics system). The EVÈNMAN event row for KONSTRIKSYON is resolved or
    created lazily so the existing share analytics stay centralised."""
    data = request.get_json(silent=True) or {}
    channel = (data.get('channel') or request.form.get('channel') or '').strip()
    if channel not in SHARE_CHANNELS:
        return jsonify({'error': 'channel invalide'}), 400
    try:
        from app.models.events import Event, EventShare, _seed_sos_event
        from datetime import datetime as _dt
        event = Event.query.filter_by(slug=svc.SLUG).first()
        if event is None:
            _seed_sos_event(
                slug=svc.SLUG,
                title='KONSTRIKSYON TANP LAN',
                start_at=_dt(2026, 1, 1, 0, 0),
                end_at=_dt(2027, 12, 31, 23, 59),
                summary=svc.PRINCIPAL_MESSAGE,
            )
            event = Event.query.filter_by(slug=svc.SLUG).first()
        if event is not None:
            db.session.add(EventShare(event_id=event.id, channel=channel))
            db.session.commit()
    except Exception as exc:
        db.session.rollback()
        logger.warning('konstriksyon share counter failed: %s', exc)
    return ('', 204)


# ═══════════════════════════ ADMIN ═══════════════════════════
def _admin_filters():
    return {
        'q': (request.args.get('q') or '').strip()[:100],
        'status': (request.args.get('status') or '').strip().upper()[:20],
        'currency': (request.args.get('currency') or '').strip().upper()[:8],
        'method': (request.args.get('method') or '').strip().lower()[:40],
        'type': (request.args.get('type') or '').strip()[:20],
        'date_from': (request.args.get('date_from') or '').strip()[:10],
        'date_to': (request.args.get('date_to') or '').strip()[:10],
    }


def _admin_base_ctx():
    return {
        'filters': _admin_filters(),
        'counts': svc.admin_counts(),
        'payment_methods': svc.payment_methods_list(),
        'all_statuses': ALL_STATUSES,
        'all_types': ALL_CONTRIB_TYPES,
        'whatsapp': svc.whatsapp_configured()[1],
        'admin_whatsapp': svc.ADMIN_WHATSAPP,
        'slug': svc.SLUG,
    }


@admin_konstriksyon_bp.route('/', methods=['GET'])
@login_required
@admin_required
def admin_index():
    filters = _admin_filters()
    page = request.args.get('page', 1, type=int)
    q = svc.admin_query(filters)
    pagination = q.paginate(page=page, per_page=25, error_out=False)

    # Opportunistic retry of pending WhatsApp outbox rows (best effort,
    # never blocks the page if no provider is configured).
    try:
        svc.retry_pending_alerts(limit=5)
    except Exception as exc:
        logger.debug('konstriksyon retry sweep skipped: %s', exc)

    notifications, unread = svc.admin_notifications_for(current_user, limit=15)
    outbox_pending = KonstriksyonAlertOutbox.query.filter_by(status='pending').count()
    outbox_failed = KonstriksyonAlertOutbox.query.filter_by(status='failed').count()
    outbox_recent = (KonstriksyonAlertOutbox.query
                     .order_by(KonstriksyonAlertOutbox.created_at.desc())
                     .limit(12).all())
    return render_template(
        'events/konstriksyon/admin_index.html',
        pagination=pagination,
        notifications=notifications,
        unread_notifications=unread,
        outbox_pending=outbox_pending,
        outbox_failed=outbox_failed,
        outbox_recent=outbox_recent,
        **_admin_base_ctx(),
    )


@admin_konstriksyon_bp.route('/dossier/<contribution_id>', methods=['GET'])
@login_required
@admin_required
def detail(contribution_id):
    contrib = db.session.get(KonstriksyonContribution, contribution_id)
    if not contrib:
        abort(404)
    return render_template(
        'events/konstriksyon/admin_detail.html',
        contrib=contrib,
        proofs=contrib.proofs,
        history=contrib.history,
        alerts=contrib.alerts,
        can_confirm=contrib.status in (STATUS_PENDING, STATUS_WORK_PENDING),
        **_admin_base_ctx(),
    )


@admin_konstriksyon_bp.route('/dossier/<contribution_id>/konfime', methods=['POST'])
@login_required
@admin_required
def confirm(contribution_id):
    ok, message, contrib = svc.confirm_contribution(
        contribution_id, current_user, note=request.form.get('note'))
    flash(message, 'success' if ok else 'error')
    return redirect(url_for('admin_konstriksyon.detail', contribution_id=contribution_id))


@admin_konstriksyon_bp.route('/dossier/<contribution_id>/rejete', methods=['POST'])
@login_required
@admin_required
def reject(contribution_id):
    ok, message, contrib = svc.reject_contribution(
        contribution_id, current_user, note=request.form.get('note'))
    flash(message, 'success' if ok else 'error')
    return redirect(url_for('admin_konstriksyon.detail', contribution_id=contribution_id))


@admin_konstriksyon_bp.route('/dossier/<contribution_id>/note', methods=['POST'])
@login_required
@admin_required
def add_note(contribution_id):
    ok, message = svc.add_admin_note(contribution_id, current_user,
                                     request.form.get('note'))
    flash(message, 'success' if ok else 'error')
    return redirect(url_for('admin_konstriksyon.detail', contribution_id=contribution_id))


@admin_konstriksyon_bp.route('/dossier/<contribution_id>/efase-test', methods=['POST'])
@login_required
@admin_required
def delete_test(contribution_id):
    ok, message = svc.delete_test_contribution(contribution_id)
    flash(message, 'success' if ok else 'error')
    if ok:
        return redirect(url_for('admin_konstriksyon.admin_index'))
    return redirect(url_for('admin_konstriksyon.detail', contribution_id=contribution_id))


@admin_konstriksyon_bp.route('/preuve/<proof_id>', methods=['GET'])
@login_required
@admin_required
def proof(proof_id):
    row = db.session.get(KonstriksyonProofFile, proof_id)
    if not row:
        abort(404)
    path = svc.proof_dir() + '/' + row.stored_name
    import os
    if not os.path.isfile(path):
        abort(404)
    return send_file(path, mimetype=row.mime or 'application/octet-stream',
                     as_attachment=False, download_name=row.original_name or row.stored_name)


@admin_konstriksyon_bp.route('/export/<fmt>', methods=['GET'])
@login_required
@admin_required
def export(fmt):
    fmt = (fmt or '').lower()
    contribs = svc.admin_query(_admin_filters()).limit(5000).all()
    if fmt in ('excel', 'xlsx'):
        bio, mime, filename = svc.export_excel(contribs)
    elif fmt == 'pdf':
        bio, mime, filename = svc.export_pdf(contribs)
    else:
        abort(404)
    return send_file(bio, mimetype=mime, as_attachment=True, download_name=filename)


@admin_konstriksyon_bp.route('/notifications/<int:notification_id>/lu', methods=['POST'])
@login_required
@admin_required
def mark_notification_read(notification_id):
    svc.mark_admin_notification_read(current_user, notification_id)
    return redirect(url_for('admin_konstriksyon.admin_index') + '#notifications')


@admin_konstriksyon_bp.route('/relance', methods=['POST'])
@login_required
@admin_required
def retry_alerts():
    result = svc.retry_pending_alerts(limit=20)
    flash(f"Relansman WhatsApp: {result['sent']} voye, {result['failed']} an atant/echwe.",
          'success' if result['sent'] else 'info')
    return redirect(url_for('admin_konstriksyon.admin_index') + '#notifications')
