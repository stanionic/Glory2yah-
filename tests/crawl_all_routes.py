"""Crawl EVERY parameterless GET route of the application as visitor / member / admin and report server errors.
Run: PYTHONPATH=. python tests/crawl_all_routes.py   (uses an in-memory test DB; no network)."""
import os, sys, uuid, json, collections
os.environ.setdefault('FLASK_ENV', 'testing'); os.environ.setdefault('SECRET_KEY', 'crawl-secret')
from app import create_app, db, limiter
from app.models.user import User

SKIP = ('/static', '/socket.io', '/logout', '/shutdown', '/admin/db-migration/download', '/konferans/facebook', '/wifi/gateway')
def module_of(rule):
    parts = [p for p in rule.split('/') if p]
    return parts[0] if parts else 'home'

def main():
    app = create_app('testing'); app.config['WTF_CSRF_ENABLED'] = False; limiter.enabled = False
    with app.app_context():
        for pseudo, adm in (('crawlmember', False), ('crawladmin', True)):
            u = User(whatsapp='+5093' + str(uuid.uuid4().int)[:7], pseudo=pseudo, name=pseudo.title(), auth_provider='whatsapp', is_active=True, is_admin=adm)
            u.set_password('Str0ng-Passw0rd!'); db.session.add(u)
        db.session.commit()
        ids = {p: User.query.filter_by(pseudo=p).one().id for p in ('crawlmember', 'crawladmin')}
    rules = sorted({r.rule for r in app.url_map.iter_rules() if 'GET' in r.methods and '<' not in r.rule and not r.rule.startswith(SKIP)})
    print('routes to crawl:', len(rules))
    def client(role):
        c = app.test_client()
        if role != 'visitor':
            with c.session_transaction() as s:
                s['_user_id'] = str(ids['crawl' + role]); s['_fresh'] = True
        return c
    stats = collections.defaultdict(lambda: collections.Counter()); errors = []
    for role in ('visitor', 'member', 'admin'):
        c = client(role)
        for rule in rules:
            try:
                r = c.get(rule, follow_redirects=False)
                code = r.status_code
            except Exception as e:                       # testing mode propagates exceptions: that IS a 500
                code = 500; errors.append((role, rule, f'{type(e).__name__}: {str(e)[:150]}'))
            if code >= 500 and not errors[-1:] == [(role, rule, errors[-1][2] if errors else '')]:
                errors.append((role, rule, f'HTTP {code}'))
            stats[module_of(rule)][code // 100 * 100] += 1
    print('\nmodule                 2xx  3xx  4xx  5xx')
    for m in sorted(stats):
        c = stats[m]; print(f'{m[:22]:22} {c[200]:4} {c[300]:4} {c[400]:4} {c[500]:4}')
    print('\nSERVER ERRORS (5xx / exceptions):', len(errors))
    seen = set()
    for role, rule, msg in errors:
        if (rule, msg) in seen: continue
        seen.add((rule, msg)); print(f'  [{role:7}] {rule:45} {msg}')
    with app.app_context():
        db.session.remove(); db.drop_all()
    return 1 if errors else 0
if __name__ == '__main__':
    sys.exit(main())
