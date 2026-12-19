"""Admin CRUD for the "SÈVIS YO" catalog.

Mounted at ``/admin/services`` so every service shown in the public services
popup is visible and manageable from the admin dashboard. Uses the existing
admin authentication/CSRF stack and performs no destructive schema change.
"""
from flask import (
    Blueprint, current_app, flash, redirect, render_template, request, url_for,
)
from flask_login import current_user, login_required

from app import db
from app.models.service_catalog import ServiceItem
from app.services.notification_service import admin_event
from app.services.service_catalog import (
    get_fallback_service_items, list_service_items, validate_service_payload,
)
from app.utils.security import admin_required

admin_services_bp = Blueprint('admin_services', __name__)


def _actor():
    try:
        return (getattr(current_user, 'pseudo', '')
                or getattr(current_user, 'whatsapp', '')
                or f'user#{getattr(current_user, "id", "?")}')
    except Exception:
        return 'admin'


def _list_items_safe():
    """Never let a catalog read failure break the admin dashboard/pages."""
    try:
        return list_service_items(include_inactive=True), True
    except Exception as exc:
        current_app.logger.warning(f'service catalog unavailable: {exc}')
        return get_fallback_service_items(), False


def _form_from_dict(data):
    return {
        'key': data.get('key', ''),
        'name': data.get('name', ''),
        'icon': data.get('icon', '🚀'),
        'href': data.get('href', ''),
        'description': data.get('description', ''),
        'sort_order': data.get('sort_order', 100),
        'is_active': bool(data.get('is_active', True)),
    }


def _form_from_request():
    return {
        'key': (request.form.get('key') or '').strip(),
        'name': (request.form.get('name') or '').strip(),
        'icon': (request.form.get('icon') or '').strip() or '🚀',
        'href': (request.form.get('href') or '').strip(),
        'description': (request.form.get('description') or '').strip(),
        'sort_order': (request.form.get('sort_order') or '').strip(),
        'is_active': request.form.get('is_active') in ('on', '1', 'true', 'True', 'yes'),
    }


@admin_services_bp.route('/', methods=['GET'])
@login_required
@admin_required
def index():
    """Read: list every service (active and inactive) for administration."""
    items, catalog_ok = _list_items_safe()
    stats = {
        'total': len(items),
        'active': sum(1 for i in items if i.get('is_active')),
        'inactive': sum(1 for i in items if not i.get('is_active')),
    }
    return render_template(
        'admin_services.html',
        items=items,
        stats=stats,
        catalog_ok=catalog_ok,
    )


@admin_services_bp.route('/new', methods=['GET', 'POST'])
@login_required
@admin_required
def create():
    """Create: add a new service to the public Sèvis yo popup."""
    form = {
        'key': '', 'name': '', 'icon': '🚀', 'href': '/',
        'description': '', 'sort_order': 100, 'is_active': True,
    }
    if request.method == 'POST':
        form = _form_from_request()
        data, errors = validate_service_payload(request.form)
        if errors:
            for err in errors:
                flash(err, 'error')
            return render_template(
                'admin_service_form.html', mode='create', form=form, item=None,
            )
        try:
            item = ServiceItem(
                key=data['key'],
                name=data['name'],
                icon=data['icon'],
                href=data['href'],
                description=data['description'],
                sort_order=data['sort_order'],
                is_active=data['is_active'],
                updated_by=_actor(),
            )
            db.session.add(item)
            db.session.commit()
            admin_event(
                'SÈVIS KREYE',
                f"{data['name']} ({data['key']}) → {data['href']}",
                actor=_actor(), send_whatsapp=False,
            )
            current_app.logger.info(
                'ADMIN SERVICES create key=%s href=%s by=%s',
                data['key'], data['href'], _actor(),
            )
            flash(f"Sèvis « {data['name']} » kreye avèk siksè.", 'success')
            return redirect(url_for('admin_services.index'))
        except Exception as exc:
            db.session.rollback()
            current_app.logger.error(f'create service failed: {type(exc).__name__}: {exc}')
            flash('Erè pandan kreyasyon sèvis la. Tanpri eseye ankò.', 'error')
    return render_template(
        'admin_service_form.html', mode='create', form=form, item=None,
    )


@admin_services_bp.route('/<int:item_id>/edit', methods=['GET', 'POST'])
@login_required
@admin_required
def edit(item_id):
    """Update: rename, relink, reorder or (de)activate an existing service."""
    item = db.session.get(ServiceItem, item_id)
    if item is None:
        from flask import abort
        abort(404)
    form = _form_from_dict(item.to_dict())
    if request.method == 'POST':
        form = _form_from_request()
        data, errors = validate_service_payload(request.form, item_id=item.id)
        if errors:
            for err in errors:
                flash(err, 'error')
            return render_template(
                'admin_service_form.html', mode='edit', form=form, item=item,
            )
        try:
            item.key = data['key']
            item.name = data['name']
            item.icon = data['icon']
            item.href = data['href']
            item.description = data['description']
            item.sort_order = data['sort_order']
            item.is_active = data['is_active']
            item.updated_by = _actor()
            db.session.commit()
            admin_event(
                'SÈVIS MODIFYE',
                f"{data['name']} ({data['key']}) → {data['href']}"
                f"{'' if data['is_active'] else ' [inaktif]'}",
                actor=_actor(), send_whatsapp=False,
            )
            current_app.logger.info(
                'ADMIN SERVICES edit id=%s key=%s href=%s active=%s by=%s',
                item.id, data['key'], data['href'], data['is_active'], _actor(),
            )
            flash(f"Sèvis « {data['name']} » mete ajou avèk siksè.", 'success')
            return redirect(url_for('admin_services.index'))
        except Exception as exc:
            db.session.rollback()
            current_app.logger.error(f'edit service failed: {type(exc).__name__}: {exc}')
            flash('Erè pandan mizajou sèvis la. Tanpri eseye ankò.', 'error')
    return render_template(
        'admin_service_form.html', mode='edit', form=form, item=item,
    )


@admin_services_bp.route('/<int:item_id>/toggle', methods=['POST'])
@login_required
@admin_required
def toggle(item_id):
    """Update (boolean): show/hide a service in the public Sèvis yo popup."""
    item = db.session.get(ServiceItem, item_id)
    if item is None:
        from flask import abort
        abort(404)
    try:
        item.is_active = not bool(item.is_active)
        item.updated_by = _actor()
        db.session.commit()
        state = 'aktive' if item.is_active else 'dezaktive'
        admin_event(
            'SÈVIS ' + state.upper(),
            f"{item.name} ({item.key})", actor=_actor(), send_whatsapp=False,
        )
        current_app.logger.info(
            'ADMIN SERVICES toggle id=%s active=%s by=%s',
            item.id, item.is_active, _actor(),
        )
        flash(f"Sèvis « {item.name} » {state}.", 'success')
    except Exception as exc:
        db.session.rollback()
        current_app.logger.error(f'toggle service failed: {type(exc).__name__}: {exc}')
        flash('Erè pandan chanjman estati sèvis la.', 'error')
    return redirect(url_for('admin_services.index'))


@admin_services_bp.route('/<int:item_id>/delete', methods=['POST'])
@login_required
@admin_required
def delete(item_id):
    """Delete: remove a service from both the catalog and the public popup."""
    item = db.session.get(ServiceItem, item_id)
    if item is None:
        from flask import abort
        abort(404)
    label = f'{item.name} ({item.key})'
    try:
        db.session.delete(item)
        db.session.commit()
        admin_event('SÈVIS EFASE', label, actor=_actor(), send_whatsapp=False)
        current_app.logger.info(
            'ADMIN SERVICES delete id=%s %s by=%s', item_id, label, _actor(),
        )
        flash(f'Sèvis « {label} » efase avèk siksè.', 'success')
    except Exception as exc:
        db.session.rollback()
        current_app.logger.error(f'delete service failed: {type(exc).__name__}: {exc}')
        flash('Erè pandan efasman sèvis la.', 'error')
    return redirect(url_for('admin_services.index'))
