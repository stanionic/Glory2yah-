"""SÈVIS YO catalog service: defaults, validation, seeding and safe lookups.

The public "Sèvis yo" popup is data-driven from the ``service_items`` table.
Defaults mirror the 13 services that used to be hard-coded in base.html, with
the broken ``/GlorYah_IA`` link corrected to the real ``/gloryah-ia`` route.
If the table is unavailable (fresh DB before create_all, transient DB error),
callers transparently receive the default list so the layout never breaks.
"""
import re

from app import db

DEFAULT_SERVICES = [
    {'key': 'gadematch', 'name': 'GADE TV', 'icon': '📺',
     'href': '/gadematch', 'description': 'TV direk', 'sort_order': 10},
    {'key': 'gkach', 'name': 'GKach', 'icon': '🪙',
     'href': '/achte_gkach', 'description': 'Achte Gkach', 'sort_order': 20},
    {'key': 'fet', 'name': 'Fèt', 'icon': '🎉',
     'href': '/fet', 'description': 'Kreye envitasyon', 'sort_order': 30},
    {'key': 'konferans', 'name': 'Konferans', 'icon': '📹',
     'href': '/konferans', 'description': 'Reyinyon videyo', 'sort_order': 40},
    {'key': 'events', 'name': 'Evènman', 'icon': '🗓️',
     'href': '/events', 'description': 'SOS ALO LEGLIZ', 'sort_order': 50},
    {'key': 'ecole_biblique', 'name': 'Lekòl Biblik', 'icon': '🎓',
     'href': '/ecole_biblique', 'description': 'Etidye Bib', 'sort_order': 60},
    {'key': 'dok', 'name': 'Dòk GlorYah', 'icon': '🏥',
     'href': '/dok', 'description': 'Konsèy sante', 'sort_order': 70},
    {'key': 'gloryah_ia', 'name': 'GlorYah IA', 'icon': '🤖',
     'href': '/gloryah-ia', 'description': 'Zouti AI', 'sort_order': 80},
    {'key': 'bank', 'name': 'Bank G2Y', 'icon': '🏦',
     'href': '/bank', 'description': 'Prêt & Envestisman', 'sort_order': 90},
    {'key': 'gforms', 'name': 'G-Forms', 'icon': '📋',
     'href': '/forms', 'description': 'Fòmilè', 'sort_order': 100},
    {'key': 'jere_biznis', 'name': 'Jere Biznis', 'icon': '🏢',
     'href': '/jere-biznis', 'description': 'Jesyon enstitisyon', 'sort_order': 110},
    {'key': 'mennenm', 'name': 'Mennenm', 'icon': '🚗',
     'href': '/mennenm', 'description': 'Jwenn chofè', 'sort_order': 120},
    {'key': 'wifi', 'name': 'Wi-Fi Zone', 'icon': '📶',
     'href': '/wifi/zone', 'description': 'Rezo Entènèt', 'sort_order': 130},
]

_KEY_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{1,63}$')
_HREF_RE = re.compile(r'^/[A-Za-z0-9/_\-?=&.#%+~]*$')


def _defaults_as_dicts():
    return [dict(item) for item in DEFAULT_SERVICES]


def default_services_menu():
    """Fallback menu list used when the catalog table cannot be read."""
    return [
        {
            'href': item['href'],
            'icon': item['icon'],
            'name': item['name'],
            'desc': item['description'],
        }
        for item in DEFAULT_SERVICES
    ]


def get_fallback_service_items():
    """Default catalog rows shaped like ServiceItem.to_dict() (admin views)."""
    rows = []
    for idx, item in enumerate(DEFAULT_SERVICES, start=1):
        row = dict(item)
        row.update({
            'id': None,
            'is_active': True,
            'updated_by': 'default',
            'sort_order': item.get('sort_order', idx * 10),
        })
        rows.append(row)
    return rows


def seed_service_items():
    """Idempotently seed the 13 default services (safe across workers)."""
    from app.models.service_catalog import ServiceItem

    if ServiceItem.query.count() > 0:
        return 0
    created = 0
    for item in DEFAULT_SERVICES:
        try:
            exists = ServiceItem.query.filter_by(key=item['key']).first()
            if exists:
                continue
            row = ServiceItem(
                key=item['key'],
                name=item['name'],
                icon=item['icon'],
                href=item['href'],
                description=item['description'],
                sort_order=item.get('sort_order', 100),
                is_active=True,
                updated_by='system',
            )
            db.session.add(row)
            db.session.commit()
            created += 1
        except Exception:
            # Another worker may have inserted the same unique key; roll back
            # and keep seeding the other keys.
            db.session.rollback()
    return created


def list_service_items(include_inactive=True):
    """Return catalog rows as plain dicts ordered for display."""
    from app.models.service_catalog import ServiceItem

    query = ServiceItem.query
    if not include_inactive:
        query = query.filter_by(is_active=True)
    rows = query.order_by(ServiceItem.sort_order.asc(), ServiceItem.id.asc()).all()
    return [row.to_dict() for row in rows]


def get_services_menu(is_admin=False):
    """Public menu items (active only). Falls back to defaults on DB errors.

    ``is_admin`` is accepted for backward compatibility with the old template
    hook; the admin tile itself is appended in base.html so the catalog stays
    strictly about the 13 public services.
    """
    try:
        rows = list_service_items(include_inactive=False)
    except Exception:
        return default_services_menu()
    return [
        {
            'href': row['href'],
            'icon': row['icon'] or '🚀',
            'name': row['name'],
            'desc': row['description'] or '',
        }
        for row in rows
    ]


def _clean(value, max_len=255):
    return (value or '').strip()[:max_len]


def validate_service_payload(form, item_id=None):
    """Validate and normalize a service form submission.

    Returns ``(data, errors)`` where ``data`` is ready for the model and
    ``errors`` is a list of human-readable messages (empty when valid).
    """
    from app.models.service_catalog import ServiceItem

    errors = []
    key = _clean(form.get('key'), 64).lower()
    name = _clean(form.get('name'), 120)
    raw_icon = (form.get('icon') or '').strip()
    icon = raw_icon[:16] or '🚀'
    href = _clean(form.get('href'), 255)
    description = _clean(form.get('description'), 255)

    if not key:
        errors.append('Klè sèvis la obligatwa (egzanp: mache).')
    elif not _KEY_RE.match(key):
        errors.append(
            'Klè a dwe gen 2 a 64 karaktè: miniskil, chif, "-" oswa "_" sèlman.'
        )
    else:
        dup = ServiceItem.query.filter(ServiceItem.key == key)
        if item_id is not None:
            dup = dup.filter(ServiceItem.id != item_id)
        if dup.first():
            errors.append(f'Klè "{key}" deja itilize pa yon lòt sèvis.')

    if not name:
        errors.append('Non sèvis la obligatwa.')
    elif len(name) < 2:
        errors.append('Non sèvis la dwe gen omwen 2 karaktè.')

    if not href:
        errors.append('Lyen (href) sèvis la obligatwa.')
    elif not href.startswith('/') or href.startswith('//'):
        errors.append('Lyen an dwe yon chemen entèn ki kòmanse ak "/" (pa "//").')
    elif not _HREF_RE.match(href):
        errors.append('Lyen an gen karaktè ki pa pèmèt.')

    raw_order = (form.get('sort_order') or '').strip()
    if raw_order == '':
        sort_order = 100
    else:
        try:
            sort_order = int(raw_order)
        except (TypeError, ValueError):
            errors.append('Lòd la dwe yon nonm antye.')
            sort_order = 100
        else:
            if sort_order < -9999 or sort_order > 9999:
                errors.append('Lòd la dwe ant -9999 ak 9999.')

    if len(raw_icon) > 16:
        errors.append('Ikòn nan twò long (16 karaktè maksimòm).')

    is_active = form.get('is_active') in ('on', '1', 'true', 'True', 'yes')

    data = {
        'key': key,
        'name': name,
        'icon': icon,
        'href': href,
        'description': description,
        'sort_order': sort_order,
        'is_active': is_active,
    }
    return data, errors
