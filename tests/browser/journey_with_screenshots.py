"""Real-browser journey (headless Firefox, phone user agent, REAL CSRF) with a screenshot per screen.
Needs: a running dev server on :5100 seeded with tests/browser/seed_demo_data.py. Output: SHOTS dir + results table."""
import json, os, sqlite3, sys, time, uuid
from selenium import webdriver
from selenium.webdriver.firefox.options import Options
from selenium.webdriver.firefox.service import Service
from selenium.webdriver.common.by import By

BASE = 'http://127.0.0.1:5100'
SHOTS = os.environ.get('SHOTS', '/tmp/shots2'); os.makedirs(SHOTS, exist_ok=True)
DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'instance', 'glory2yahpub_dev.db')
PW = 'Demo-Pass-2026'
results, shots = [], []

def db(sql, *a):
    c = sqlite3.connect(DB); r = c.execute(sql, a).fetchall(); c.close(); return r

def bal(pseudo):
    r = db("select g.gkach_balance from user_gkach g join users u on u.whatsapp=g.user_whatsapp where u.pseudo=?", pseudo)
    return int(r[0][0]) if r else 0

def new_driver():
    o = Options(); o.add_argument('-headless'); o.binary_location = '/tmp/ffenv/bin/firefox'
    o.set_preference('general.useragent.override', 'Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Mobile Safari/537.36')
    d = webdriver.Firefox(options=o, service=Service('/tmp/ffenv/bin/geckodriver', log_output='/tmp/gecko_j.log'))
    d.set_window_size(390, 900); d.set_page_load_timeout(45); return d

def shot(d, name, note=''):
    d.execute_script("document.querySelectorAll('[id*=install], [class*=install-modal], [class*=pwa]').forEach(e=>{ if(getComputedStyle(e).position==='fixed' && e.offsetHeight>200) e.style.display='none'; });")
    path = f'{SHOTS}/{name}.png'; d.save_full_page_screenshot(path)
    info = d.execute_script("return {t: document.title, o: document.documentElement.scrollWidth > document.documentElement.clientWidth + 1}")
    shots.append({'file': name + '.png', 'url': d.current_url.replace(BASE, ''), 'title': info['t'], 'overflow': info['o'], 'note': note})

def check(label, ok, detail=''):
    results.append({'check': label, 'ok': bool(ok), 'detail': detail}); print(('PASS' if ok else 'FAIL'), '-', label, detail)

def go(d, path, wait=1.0):
    d.get(BASE + path); time.sleep(wait)

def accept_confirms(d):
    d.execute_script("window.confirm = function(){ return true; };")

def login(d, pseudo):
    go(d, '/auth/logout', 0.5); go(d, '/auth/login')
    pw = d.find_element(By.CSS_SELECTOR, 'input[type=password]'); form = pw.find_element(By.XPATH, './ancestor::form')
    f = [e for e in form.find_elements(By.CSS_SELECTOR, 'input') if e.get_attribute('type') in ('text', 'tel', 'email', None, '') and e.is_displayed()]
    f[0].send_keys(pseudo); pw.send_keys(PW)
    btn = [b for b in form.find_elements(By.CSS_SELECTOR, 'button, input[type=submit]') if b.is_displayed()][-1]
    d.execute_script('arguments[0].click()', btn); time.sleep(2.5)
    return d.current_url.replace(BASE, '')

def flash_text(d):
    return d.execute_script("return Array.from(document.querySelectorAll('.alert, .flash, .bk-flash, [role=alert], .bk-alert, .toast')).map(e=>e.innerText.trim()).filter(Boolean).join(' | ')")

def post_form(d, action_part, values=None):
    """Fill & submit the REAL form (with its CSRF token) whose action contains action_part."""
    ok = d.execute_script("""var part=arguments[0], vals=arguments[1]||{};
      var f=Array.from(document.forms).find(x=>x.action.indexOf(part)>=0); if(!f) return false;
      for (var k in vals){ var i=f.querySelector('[name='+k+']'); if(i) i.value=vals[k]; }
      f.submit(); return true;""", action_part, values)
    time.sleep(2.0); return ok

d = new_driver()
try:
    # ------------------------------------------------------------------ anonymous
    go(d, '/'); shot(d, '01_accueil_anonyme')
    go(d, '/auth/register'); shot(d, '02_inscription_conseil_mot_de_passe')
    tag = uuid.uuid4().hex[:6]; n = int(uuid.uuid4().int % 900000) + 100000
    def signup(pw, pseudo, wa):
        go(d, '/auth/register')
        d.find_element(By.ID, 'name').send_keys('Jean Demo'); d.find_element(By.ID, 'pseudo').send_keys(pseudo)
        d.find_element(By.ID, 'whatsapp').send_keys(wa); d.find_element(By.ID, 'password').send_keys(pw)
        form = d.find_element(By.ID, 'password').find_element(By.XPATH, './ancestor::form')
        btn = [b for b in form.find_elements(By.CSS_SELECTOR, 'button, input[type=submit]') if b.is_displayed()][-1]
        d.execute_script('arguments[0].click()', btn); time.sleep(2.5)
    signup('pass123', 'old' + tag, f'+509331{n}'); shot(d, '03_inscription_ancien_exemple_refuse')
    check('signup with the old hint password pass123 is refused', d.current_url.endswith('/auth/register') and not db("select 1 from users where pseudo=?", 'old' + tag))
    signup('Mango2026', 'new' + tag, f'+509332{n}'); shot(d, '04_inscription_reussie_bienvenue')
    check('signup with a valid password creates the account and logs in', bool(db("select 1 from users where pseudo=?", 'new' + tag)) and '/auth/register' not in d.current_url)
    go(d, '/auth/logout', 0.5); go(d, '/auth/login'); shot(d, '05_connexion')
    go(d, '/tv'); shot(d, '06_gade_tv_anonyme')

    # ------------------------------------------------------------------ member A: ads, wallet, bank, jere biznis, konferans, IA
    check('member A logs in through the real form', '/auth/login' not in login(d, 'demomembre'))
    go(d, '/auth/ads/performance'); shot(d, '10_annonceur_performance')
    go(d, '/gkach/wallet'); shot(d, '11_portefeuille_gkach')
    go(d, '/bank/'); shot(d, '12_banque_tableau_de_bord')
    go(d, '/bank/loans'); shot(d, '13_prets_avant_remboursement')
    a0 = bal('demomembre')
    post_form(d, '/bank/loans/repay/', {'amount': '300'}); shot(d, '14_pret_apres_remboursement_300')
    check('repayment of 300 debits exactly 300 and is recorded', bal('demomembre') == a0 - 300 and db("select coalesce(sum(amount),0) from loan_repayments")[0][0] == 300, f'balance {a0} -> {bal("demomembre")}')
    go(d, '/bank/investments/my'); shot(d, '15_investissements_echu_bouton_reclamer')
    html = d.page_source
    check('matured investment shows the no-penalty collect button', 'rive nan tèm' in html and 'Reklame' in html)
    a1 = bal('demomembre'); accept_confirms(d)
    d.execute_script("""var f=Array.from(document.forms).find(x=>x.action.indexOf('/bank/investments/withdraw/')>=0 && x.innerText.indexOf('Reklame')>=0); if(f) f.submit();"""); time.sleep(2.2)
    shot(d, '16_investissement_apres_encaissement')
    check('matured investment pays principal+return (1100) once, no penalty', bal('demomembre') == a1 + 1100, f'{a1} -> {bal("demomembre")}')
    go(d, '/jere-biznis/'); shot(d, '17_jere_biznis')
    go(d, '/konferans/'); shot(d, '18_konferans_lobby')
    go(d, '/gloryah-ia/'); time.sleep(1)
    box = [e for e in d.find_elements(By.CSS_SELECTOR, 'textarea, input[type=text]') if e.is_displayed()]
    if box:
        box[0].send_keys('Bonjou, kisa Glory2YahPub ye?')
        btns = [b for b in d.find_elements(By.CSS_SELECTOR, 'button') if b.is_displayed() and ('voye' in b.text.lower() or 'send' in b.text.lower() or b.get_attribute('type') == 'submit' or b.get_attribute('id') in ('sendBtn', 'send-btn'))]
        (btns[0] if btns else box[0]).send_keys('\n') if not btns else d.execute_script('arguments[0].click()', btns[0])
        time.sleep(4)
    shot(d, '19_gloryah_ia_conversation')
    ai_msgs = d.execute_script("return Array.from(document.querySelectorAll('.message.ai')).map(e=>e.innerText.trim())")
    check('GLORYAH IA shows a real answer in the browser (no JSON.parse / CSRF error)',
          len(ai_msgs) >= 2 and 'JSON' not in ai_msgs[-1] and 'pa disponib' not in ai_msgs[-1], (ai_msgs[-1][:70] if ai_msgs else 'no ai message'))
    go(d, '/dok/'); time.sleep(1.5)
    shot(d, '19b_dok_assistant_sante_avant')
    before = len(d.find_element(By.TAG_NAME, 'body').text)
    ta = [e for e in d.find_elements(By.CSS_SELECTOR, 'textarea') if e.is_displayed()]
    if ta:
        ta[0].send_keys('Mwen gen maltèt ak lafyèv depi de jou')
        btns = [b for b in d.find_elements(By.CSS_SELECTOR, 'button') if b.is_displayed() and any(k in b.text.lower() for k in ('konsèy', 'konsey', 'analiz', 'voye', 'analy'))]
        if btns: d.execute_script('arguments[0].click()', btns[0]); time.sleep(6)
    shot(d, '19c_dok_assistant_sante_apres_analyse')
    body = d.find_element(By.TAG_NAME, 'body').text
    check('DOK health assistant analyses symptoms in the browser (no JSON.parse / CSRF error)',
          bool(ta) and 'JSON.parse' not in body and 'Unexpected' not in body and len(body) > before + 150, f'text grew {before} -> {len(body)}')

    # ------------------------------------------------------------------ member B (no Gkach)
    login(d, 'demoacheteur')
    go(d, '/tv'); shot(d, '20_gade_tv_gratuit_compte_a_zero_gkach')
    check('GADE TV is free for a member with 0 Gkach', d.current_url.endswith('/tv') and 'GADE' in d.page_source.upper())
    go(d, '/admin/finance'); shot(d, '21_finances_admin_refuse_membre')
    check('a normal member cannot open the admin finance dashboard', '/admin/finance' not in d.current_url)
    prod = db("select id from loan_products where is_active=1 limit 1")[0][0]
    go(d, f'/bank/loans/apply/{prod}'); shot(d, '22_demande_de_pret_formulaire')
    post_form(d, f'/bank/loans/apply/{prod}', {'amount': '500', 'purpose': 'deuxieme demande'}); shot(d, '23_demande_refusee_un_seul_pret_ouvert')
    check('second loan application is refused (one open loan per member)', db("select count(*) from loans l join users u on u.id=l.user_id where u.pseudo='demoacheteur'")[0][0] == 1)

    # ------------------------------------------------------------------ admin: bank approval (double concurrent POST), finance
    login(d, 'demoadmin')
    go(d, '/bank/admin'); shot(d, '30_admin_banque_prets_en_attente')
    b0 = bal('demoacheteur')
    d.execute_script("""var f=Array.from(document.forms).find(x=>x.action.indexOf('/admin/loans/approve/')>=0); window.__r='none';
      if(f){ var fd=()=>new FormData(f); Promise.all([fetch(f.action,{method:'POST',body:fd(),credentials:'same-origin'}), fetch(f.action,{method:'POST',body:fd(),credentials:'same-origin'})]).then(()=>window.__r='done'); }""")
    time.sleep(4)
    go(d, '/bank/admin'); shot(d, '31_admin_banque_apres_double_approbation')
    paid = bal('demoacheteur') - b0
    check('approving the SAME loan twice at the same instant disburses it exactly once (880 total due, 800 principal)', paid == 800, f'disbursed {paid} Gkach')
    go(d, '/admin/finance'); shot(d, '32_admin_finances_tableau_de_bord')
    go(d, '/admin/finance/summary'); shot(d, '33_admin_finances_json_banque')
    go(d, '/admin/fraud/suspicious-referrers'); shot(d, '34_admin_fraude_parrains_suspects')
    go(d, '/wifi/admin/policy'); shot(d, '35_admin_wifi_politique')

    # ------------------------------------------------------------------ WiFi vendor
    login(d, 'demovendeur')
    go(d, '/wifi/vendor/dashboard'); shot(d, '40_wifi_vendeur_tableau_de_bord')
    go(d, '/wifi/vendor/packages'); shot(d, '41_wifi_vendeur_forfaits')
    go(d, '/wifi/vendor/payments'); shot(d, '42_wifi_vendeur_paiements_abonnement')
finally:
    d.quit()
json.dump({'results': results, 'shots': shots}, open(f'{SHOTS}/results.json', 'w'), ensure_ascii=False, indent=1)
print(f"\n{sum(r['ok'] for r in results)}/{len(results)} checks passed | {len(shots)} screenshots | pages with horizontal overflow: {[s['file'] for s in shots if s['overflow']]}")
