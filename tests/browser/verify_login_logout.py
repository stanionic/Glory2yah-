"""Login / logout verified in REAL browsers (real CSRF): per-device logout, cookie replay refused, wrong password, lockout."""
import json, os, time, uuid
from selenium import webdriver
from selenium.webdriver.firefox.options import Options
from selenium.webdriver.firefox.service import Service
from selenium.webdriver.common.by import By

BASE = 'http://127.0.0.1:5100'; SHOTS = os.environ.get('SHOTS', '/tmp/shots_login'); os.makedirs(SHOTS, exist_ok=True)
results = []
def check(l, ok, d=''):
    results.append({'check': l, 'ok': bool(ok), 'detail': d}); print(('PASS' if ok else 'FAIL'), '-', l, d)
def drv(tag):
    o = Options(); o.add_argument('-headless'); o.binary_location = '/tmp/ffenv/bin/firefox'
    d = webdriver.Firefox(options=o, service=Service('/tmp/ffenv/bin/geckodriver', log_output=f'/tmp/gecko_{tag}.log')); d.set_window_size(500, 900); return d
def shot(d, n):
    d.execute_script("document.querySelectorAll('[id*=install], [class*=install-modal]').forEach(e=>{ if(getComputedStyle(e).position==='fixed' && e.offsetHeight>200) e.style.display='none'; });")
    d.save_full_page_screenshot(f'{SHOTS}/{n}.png')
def signup(d, pseudo, wa, pw='Mango2026'):
    d.get(BASE + '/auth/logout'); time.sleep(0.5); d.get(BASE + '/auth/register'); time.sleep(1)
    d.find_element(By.ID, 'name').send_keys('Test Login'); d.find_element(By.ID, 'pseudo').send_keys(pseudo)
    d.find_element(By.ID, 'whatsapp').send_keys(wa); d.find_element(By.ID, 'password').send_keys(pw)
    d.execute_script('arguments[0].submit()', d.find_element(By.ID, 'password').find_element(By.XPATH, './ancestor::form')); time.sleep(2.5)
def login(d, ident, pw):
    d.get(BASE + '/auth/logout'); time.sleep(0.5); d.get(BASE + '/auth/login'); time.sleep(1)
    p = d.find_element(By.CSS_SELECTOR, 'input[type=password]'); f = p.find_element(By.XPATH, './ancestor::form')
    t = [e for e in f.find_elements(By.CSS_SELECTOR, 'input') if e.get_attribute('type') in ('text', 'tel', 'email', None, '') and e.is_displayed()]
    t[0].send_keys(ident); p.send_keys(pw); d.execute_script('arguments[0].submit()', f); time.sleep(2.5)
def authed(d):
    d.get(BASE + '/auth/ads'); time.sleep(1); return '/auth/login' not in d.current_url
A = B = R = None
try:
    A, B = drv('la'), drv('lb')
    tag = uuid.uuid4().hex[:6]; n = int(uuid.uuid4().int % 9000000) + 1000000; pseudo, wa = 'lg' + tag, f'+50935{n}'
    signup(A, pseudo, wa); check('new member signs up and is logged in', authed(A))
    login(A, pseudo, 'Mango2026'); login(B, wa, 'Mango2026')       # same account on two "devices", one by pseudo, one by phone number
    check('device A logged in by pseudo', authed(A)); check('device B logged in by phone number', authed(B))
    shot(A, 'login_01_connecte')
    cookies = [c for c in A.get_cookies() if c['name'] in ('glory2yah_session', 'glory2yah_remember')]
    check('both the session and the remember cookies are issued', {c['name'] for c in cookies} == {'glory2yah_session', 'glory2yah_remember'})
    A.get(BASE + '/auth/logout'); time.sleep(1.5); shot(A, 'login_02_apres_deconnexion')
    check('after logout device A is logged out', not authed(A))
    check('logout on device A did NOT log out device B (per-device sessions)', authed(B))
    R = drv('lr'); R.get(BASE + '/auth/login'); time.sleep(1)
    for c in cookies: R.add_cookie({k: c[k] for k in ('name', 'value', 'path') if k in c})
    check('REPLAYING the cookies copied before logout (in a brand-new browser) is refused', not authed(R))
    shot(R, 'login_03_rejeu_cookies_refuse')
    login(A, pseudo, 'Mango2026'); check('logging in again works after a logout', authed(A))
    # wrong password then lockout, shown to the user
    login(A, pseudo, 'mauvais-mot-de-passe'); shot(A, 'login_04_mauvais_mot_de_passe')
    txt = A.find_element(By.TAG_NAME, 'body').text
    check('a wrong password shows a clear, generic message', ('modpas' in txt.lower() or 'envalid' in txt.lower()) and '/auth/login' in A.current_url)
    for i in range(6): login(A, pseudo, f'faux-{i}')
    login(A, pseudo, 'Mango2026'); shot(A, 'login_05_compte_verrouille')
    check('after repeated failures even the right password is refused for a while (brute-force lock)', not authed(A))
finally:
    for d in (A, B, R):
        try: d.quit()
        except Exception: pass
print(f"\n{sum(r['ok'] for r in results)}/{len(results)} login/logout checks passed")
