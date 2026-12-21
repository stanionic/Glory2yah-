"""REAL test of the 45-free-minutes rule inside a live call (two Firefox browsers, fake camera/mic).
Server must run with KONFERANS_BILLING_WATCH_SECONDS=5. Owner = demomembre (has Gkach, no Konferans plan)."""
import json, os, sqlite3, time
from datetime import datetime, timedelta
from selenium import webdriver
from selenium.webdriver.firefox.options import Options
from selenium.webdriver.firefox.service import Service
from selenium.webdriver.common.by import By

BASE = 'http://127.0.0.1:5100'; PW = 'Demo-Pass-2026'; SHOTS = os.environ.get('SHOTS', '/tmp/shots_visio'); os.makedirs(SHOTS, exist_ok=True)
DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'instance', 'glory2yahpub_dev.db')
results = []
def db(sql, *a):
    c = sqlite3.connect(DB); r = c.execute(sql, a); out = r.fetchall(); c.commit(); c.close(); return out
def bal(p):
    r = db("select g.gkach_balance from user_gkach g join users u on u.whatsapp=g.user_whatsapp where u.pseudo=?", p); return int(r[0][0]) if r else 0
def check(l, ok, d=''):
    results.append({'check': l, 'ok': bool(ok), 'detail': d}); print(('PASS' if ok else 'FAIL'), '-', l, d)
def drv(tag):
    o = Options(); o.add_argument('-headless'); o.binary_location = '/tmp/ffenv/bin/firefox'
    for k, v in {'media.navigator.streams.fake': True, 'media.navigator.permission.disabled': True, 'media.autoplay.default': 0,
                 'media.peerconnection.ice.loopback': True, 'media.peerconnection.ice.obfuscate_host_addresses': False}.items(): o.set_preference(k, v)
    d = webdriver.Firefox(options=o, service=Service('/tmp/ffenv/bin/geckodriver', log_output=f'/tmp/gecko_{tag}.log')); d.set_window_size(500, 900); return d
def login(d, pseudo):
    d.get(BASE + '/auth/logout'); time.sleep(0.5); d.get(BASE + '/auth/login'); time.sleep(1)
    pw = d.find_element(By.CSS_SELECTOR, 'input[type=password]'); f = pw.find_element(By.XPATH, './ancestor::form')
    t = [e for e in f.find_elements(By.CSS_SELECTOR, 'input') if e.get_attribute('type') in ('text', 'tel', 'email', None, '') and e.is_displayed()]
    t[0].send_keys(pseudo); pw.send_keys(PW); d.execute_script('arguments[0].submit()', f); time.sleep(2.5)
def modal(d):
    return d.execute_script("var m=document.getElementById('billingModal'); if(!m) return null; var s=getComputedStyle(m); return {display:s.display, vis:s.visibility, op:s.opacity, cls:m.className, title:(document.getElementById('billingModalTitle')||{}).innerText||''}")
def modal_open(d):
    m = modal(d); return bool(m) and m['display'] != 'none' and m['vis'] != 'hidden' and float(m['op'] or 1) > 0.5
def shot(d, n):
    d.execute_script("document.querySelectorAll('[id*=install], [class*=install-modal]').forEach(e=>{ if(getComputedStyle(e).position==='fixed' && e.offsetHeight>200 && e.id!=='billingModal') e.style.display='none'; });")
    d.save_full_page_screenshot(f'{SHOTS}/{n}.png')
A = B = None
try:
    A, B = drv('o2'), drv('g2'); A.set_script_timeout(30)
    login(A, 'demomembre'); login(B, 'demoacheteur')
    A.get(BASE + '/konferans/'); time.sleep(1.5)
    room = A.execute_async_script("""const cb=arguments[arguments.length-1]; fetch('/konferans/create_room',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({room_name:'Culte 90 min',access_mode:'open'})}).then(r=>r.json()).then(cb).catch(e=>cb({success:false,error:String(e)}));""")
    code, rid = room['room_code'], room['room_id']
    old = (datetime.utcnow() - timedelta(minutes=90)).strftime('%Y-%m-%d %H:%M:%S.%f')
    db("update konferans_rooms set started_at=? where room_id=?", old, rid)
    check('the room is 90 minutes old and the owner has no Konferans plan', db("select count(*) from konferans_subscriptions s join users u on u.id=s.user_id where u.pseudo='demomembre'")[0][0] == 0)
    A.get(f'{BASE}/konferans/room/{code}'); B.get(f'{BASE}/konferans/room/{code}')
    deadline = time.time() + 40
    while time.time() < deadline and not (modal_open(A)):
        api = A.execute_async_script("const cb=arguments[arguments.length-1]; fetch('/konferans/api/billing/'+arguments[0]).then(r=>r.json()).then(cb).catch(e=>cb({err:String(e)}));", rid)
        print('   t+', int(40 - (deadline - time.time())), 's server says: locked =', api.get('locked'), '| entitled =', api.get('entitled'), '| elapsed =', api.get('elapsed_minutes'), 'min | modal cls =', (modal(A) or {}).get('cls'))
        time.sleep(5)
    shot(A, 'visio_10_salle_90min_proprietaire_verrouillee'); shot(B, 'visio_11_salle_90min_invite')
    check('owner sees the billing lock window after the free 45 minutes (server decided)', modal_open(A), str(modal(A)))
    # pay 500 Gkach from the lock window
    before = bal('demomembre')
    A.execute_script("var b=document.getElementById('billingPayNow'); if(b) b.click();"); time.sleep(6)
    shot(A, 'visio_12_apres_paiement_abonnement')
    sub = db("select s.status from konferans_subscriptions s join users u on u.id=s.user_id where u.pseudo='demomembre'")
    check('paying from the lock window debits exactly 500 Gkach and activates the plan', bal('demomembre') == before - 500 and sub and sub[0][0] == 'ACTIVE', f'balance {before} -> {bal("demomembre")}, sub {sub}')
    time.sleep(8)
    check('the lock window closes once the plan is active (and stays closed after the next server sweep)', not modal_open(A), str(modal(A)))
finally:
    for d in (A, B):
        try: d.quit()
        except Exception: pass
print(f"\n{sum(r['ok'] for r in results)}/{len(results)} billing-lock checks passed")
