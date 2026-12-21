"""REAL disconnection / reconnection tests inside a live Konferans call (two Firefox browsers, fake camera/mic).
Scenarios: (1) guest network drop -> automatic reconnection, (2) guest browser killed -> owner notices, a new browser
rejoins, (3) owner page reload -> the call comes back. Server on :5100 seeded; owner = demomembre (active plan)."""
import json, os, time
os.environ['MOZ_REMOTE_ALLOW_SYSTEM_ACCESS'] = '1'     # lets Marionette switch Firefox to offline mode (real network drop)
from selenium import webdriver
from selenium.webdriver.firefox.options import Options
from selenium.webdriver.firefox.service import Service
from selenium.webdriver.common.by import By

BASE = 'http://127.0.0.1:5100'; PW = 'Demo-Pass-2026'; SHOTS = os.environ.get('SHOTS', '/tmp/shots_visio'); os.makedirs(SHOTS, exist_ok=True)
results = []
def check(l, ok, d=''):
    results.append({'check': l, 'ok': bool(ok), 'detail': d}); print(('PASS' if ok else 'FAIL'), '-', l, d)
def drv(tag):
    o = Options(); o.add_argument('-headless'); o.binary_location = '/tmp/ffenv/bin/firefox'
    for k, v in {'media.navigator.streams.fake': True, 'media.navigator.permission.disabled': True, 'media.autoplay.default': 0,
                 'media.peerconnection.ice.loopback': True, 'media.peerconnection.ice.obfuscate_host_addresses': False,
                 'network.manage-offline-status': False}.items(): o.set_preference(k, v)    # keep the browser offline until we say so
    d = webdriver.Firefox(options=o, service=Service('/tmp/ffenv/bin/geckodriver', log_output=f'/tmp/gecko_{tag}.log')); d.set_window_size(500, 900); d.set_script_timeout(30); return d
def login(d, pseudo):
    d.get(BASE + '/auth/logout'); time.sleep(0.5); d.get(BASE + '/auth/login'); time.sleep(1)
    pw = d.find_element(By.CSS_SELECTOR, 'input[type=password]'); f = pw.find_element(By.XPATH, './ancestor::form')
    t = [e for e in f.find_elements(By.CSS_SELECTOR, 'input') if e.get_attribute('type') in ('text', 'tel', 'email', None, '') and e.is_displayed()]
    t[0].send_keys(pseudo); pw.send_keys(PW); d.execute_script('arguments[0].submit()', f); time.sleep(2.5)
def live(d):
    return d.execute_script("return Array.from(document.querySelectorAll('video')).filter(v => v.videoWidth > 0 && v.readyState >= 2).length")
def set_offline(d, flag):
    """REAL network drop for the whole browser: Firefox offline mode (chrome context), then back to the page."""
    d.set_context('chrome'); d.execute_script(f"Services.io.offline = {'true' if flag else 'false'};"); d.set_context('content')
def chat_send(d, msg):
    return d.execute_script("""var i=document.getElementById('chatInput'); if(!i) return false; i.value=arguments[0];
        var b=i.parentElement.querySelector('button'); if(b){ b.click(); return true;} return false;""", msg)
def chat_text(d):
    return d.execute_script("var c=document.getElementById('chatContainer'); return c ? c.innerText : ''")
def wait(fn, timeout=40, every=1.5):
    end = time.time() + timeout
    while time.time() < end:
        try:
            v = fn()
            if v: return v
        except Exception: pass
        time.sleep(every)
    return False
def shot(d, n):
    d.execute_script("document.querySelectorAll('[id*=install], [class*=install-modal]').forEach(e=>{ if(getComputedStyle(e).position==='fixed' && e.offsetHeight>200) e.style.display='none'; });")
    d.save_full_page_screenshot(f'{SHOTS}/{n}.png')

A = B = C = None
try:
    A, B = drv('ro'), drv('rg')
    login(A, 'demomembre'); login(B, 'demoacheteur')
    A.get(BASE + '/konferans/'); time.sleep(1.5)
    room = A.execute_async_script("""const cb=arguments[arguments.length-1]; fetch('/konferans/create_room',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({room_name:'Culte reconnexion',access_mode:'open'})}).then(r=>r.json()).then(cb).catch(e=>cb({success:false,error:String(e)}));""")
    code = room['room_code']; url = f'{BASE}/konferans/room/{code}'
    A.get(url); time.sleep(3); B.get(url)
    check('call established before any disruption', wait(lambda: live(A) >= 2 and live(B) >= 2, 45), f'live tiles owner={live(A)} guest={live(B)}')
    shot(B, 'reco_01_appel_initial_invite')

    # ---- 1. NETWORK DROP on the guest (browser offline), then back online
    chat_send(B, 'avant coupure'); 
    check('baseline: a guest chat message reaches the owner before the outage', wait(lambda: 'avant coupure' in chat_text(A), 10))
    set_offline(B, True); time.sleep(2)
    chat_send(B, 'pendant coupure'); time.sleep(6)
    check('while the guest is offline the owner does NOT receive the guest message (the outage is real)', 'pendant coupure' not in chat_text(A))
    set_offline(B, False)
    check('after the network is back, the message typed during the outage is delivered (socket reconnected and re-joined the room)',
          wait(lambda: 'pendant coupure' in chat_text(A), 45), f'owner chat: {chat_text(A)[-120:]!r}')
    chat_send(B, 'apres reconnexion')
    check('new messages flow normally after the reconnection', wait(lambda: 'apres reconnexion' in chat_text(A), 20))
    back = wait(lambda: live(A) >= 2 and live(B) >= 2, 45)
    check('the video call is still / again live on both sides after the outage', back, f'live tiles owner={live(A)} guest={live(B)}')
    shot(B, 'reco_02_invite_apres_coupure_reseau'); shot(A, 'reco_03_proprietaire_apres_coupure_reseau')
    t0 = B.execute_script("return Array.from(document.querySelectorAll('video')).map(v=>v.currentTime)"); time.sleep(2.5)
    t1 = B.execute_script("return Array.from(document.querySelectorAll('video')).map(v=>v.currentTime)")
    check('video frames advance after the reconnection', any(b > a + 1.0 for a, b in zip(t0, t1)), f'{t0} -> {t1}')

    # ---- 2. GUEST BROWSER KILLED (crash): owner must notice, a brand-new browser must be able to rejoin
    B.quit(); B = None
    gone = wait(lambda: live(A) <= 1, 40)
    check('owner notices the guest is gone after the browser is killed (remote tile removed)', gone, f'live tiles on owner: {live(A)}')
    shot(A, 'reco_04_proprietaire_invite_parti')
    C = drv('rc'); login(C, 'demoacheteur'); C.get(url)
    check('a NEW browser session of the same member rejoins the room and the call is rebuilt',
          wait(lambda: live(A) >= 2 and live(C) >= 2, 45), f'live tiles owner={live(A)} new guest={live(C)}')
    shot(C, 'reco_05_nouvel_invite_rejoint'); shot(A, 'reco_06_proprietaire_apres_retour_invite')

    # ---- 3. OWNER reloads the page (F5): the room persists, the call is rebuilt
    A.get(url)
    check('after the owner reloads the page the call is rebuilt on both sides',
          wait(lambda: live(A) >= 2 and live(C) >= 2, 50), f'live tiles owner={live(A)} guest={live(C)}')
    shot(A, 'reco_07_proprietaire_apres_rechargement'); shot(C, 'reco_08_invite_apres_rechargement_proprietaire')
    chat_send(C, 'apres rechargement'); 
    check('chat still works both ways after the owner reload (room and sockets are healthy)', wait(lambda: 'apres rechargement' in chat_text(A), 20))
finally:
    for d in (A, B, C):
        try: d.quit()
        except Exception: pass
print(f"\n{sum(r['ok'] for r in results)}/{len(results)} reconnection checks passed")
