"""Registration checked in a REAL browser (real CSRF): refusals show a clear message, success logs the member in."""
import json, os, sqlite3, time, uuid
from selenium import webdriver
from selenium.webdriver.firefox.options import Options
from selenium.webdriver.firefox.service import Service
from selenium.webdriver.common.by import By

BASE = 'http://127.0.0.1:5100'; SHOTS = os.environ.get('SHOTS', '/tmp/shots_reg'); os.makedirs(SHOTS, exist_ok=True)
DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'instance', 'glory2yahpub_dev.db')
results = []
def q(sql, *a):
    c = sqlite3.connect(DB); r = c.execute(sql, a).fetchall(); c.close(); return r
def check(label, ok, detail=''):
    results.append({'check': label, 'ok': bool(ok), 'detail': detail}); print(('PASS' if ok else 'FAIL'), '-', label, detail)
o = Options(); o.add_argument('-headless'); o.binary_location = '/tmp/ffenv/bin/firefox'
d = webdriver.Firefox(options=o, service=Service('/tmp/ffenv/bin/geckodriver', log_output='/tmp/gecko_reg.log')); d.set_window_size(500, 900)
def signup(name, pseudo, wa, pw, shot):
    d.get(BASE + '/auth/logout'); time.sleep(0.5); d.get(BASE + '/auth/register'); time.sleep(1)
    d.execute_script("""var f=document.getElementById('name'); f.removeAttribute('maxlength');""")
    d.find_element(By.ID, 'name').send_keys(name); d.find_element(By.ID, 'pseudo').send_keys(pseudo)
    d.find_element(By.ID, 'whatsapp').send_keys(wa); d.find_element(By.ID, 'password').send_keys(pw)
    form = d.find_element(By.ID, 'password').find_element(By.XPATH, './ancestor::form')
    d.execute_script('arguments[0].submit()', form); time.sleep(2.5)
    d.execute_script("document.querySelectorAll('[id*=install], [class*=install-modal]').forEach(e=>{ if(getComputedStyle(e).position==='fixed' && e.offsetHeight>200) e.style.display='none'; });")
    d.save_full_page_screenshot(f'{SHOTS}/{shot}.png'); return d.find_element(By.TAG_NAME, 'body').text, d.current_url.replace(BASE, '')
try:
    tag = uuid.uuid4().hex[:6]; n = int(uuid.uuid4().int % 900000) + 100000
    txt, url = signup('N' * 150, 'long' + tag, f'+509341{n}', 'Mango2026', 'reg_01_nom_trop_long')
    check('a 150-character name is refused with a clear message (column is 100)', 'twò long' in txt and not q("select 1 from users where pseudo=?", 'long' + tag), url)
    txt, url = signup('Test', 'DemoMembre', f'+509342{n}', 'Mango2026', 'reg_02_pseudo_deja_pris')
    check('a taken pseudo (different case) is refused with a message', 'deja pran' in txt, url)
    txt, url = signup('Test', 'autre' + tag, '+50932220001', 'Mango2026', 'reg_03_numero_deja_utilise')
    check('an already registered phone number sends the person to login', '/auth/login' in url and 'deja anrejistre' in txt, url)
    txt, url = signup('Marie Joseph', 'marie' + tag, f'+509343{n}', 'Mango2026', 'reg_04_inscription_reussie')
    check('a valid signup creates the account, logs in and welcomes the member', url == '/' and 'Kont ou kreye avèk siksè' in txt and bool(q("select 1 from users where pseudo=?", 'marie' + tag)), url)
    row = q("select u.is_admin, u.phone_verified, g.gkach_balance from users u join user_gkach g on g.user_id=u.id where u.pseudo=?", 'marie' + tag)
    check('the new member is not admin, phone not verified, wallet created', row and row[0][0] == 0 and row[0][1] == 0, str(row))
finally:
    d.quit()
print(f"\n{sum(r['ok'] for r in results)}/{len(results)} registration checks passed")
