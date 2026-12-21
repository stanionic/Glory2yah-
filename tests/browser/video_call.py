"""REAL video-conference test: two independent Firefox browsers (fake camera + microphone) join the same
Konferans room and must establish a live WebRTC call. Needs the dev server on :5100 seeded with seed_demo_data.py.
Output: screenshots + PASS/FAIL lines. Fake media: Firefox pref media.navigator.streams.fake."""
import json, os, sys, time
from selenium import webdriver
from selenium.webdriver.firefox.options import Options
from selenium.webdriver.firefox.service import Service
from selenium.webdriver.common.by import By

BASE = 'http://127.0.0.1:5100'; PW = 'Demo-Pass-2026'
SHOTS = os.environ.get('SHOTS', '/tmp/shots_visio'); os.makedirs(SHOTS, exist_ok=True)
results = []

def driver(tag):
    o = Options(); o.add_argument('-headless'); o.binary_location = '/tmp/ffenv/bin/firefox'
    for k, v in {'media.navigator.streams.fake': True, 'media.navigator.permission.disabled': True,
                 'media.autoplay.default': 0, 'media.autoplay.blocking_policy': 0,
                 'media.peerconnection.ice.loopback': True, 'media.peerconnection.ice.obfuscate_host_addresses': False,
                 'media.peerconnection.use_document_iceservers': True, 'media.getusermedia.audiocapture.enabled': True}.items():
        o.set_preference(k, v)
    d = webdriver.Firefox(options=o, service=Service('/tmp/ffenv/bin/geckodriver', log_output=f'/tmp/gecko_{tag}.log'))
    d.set_window_size(500, 900); d.set_page_load_timeout(60); return d

def check(label, ok, detail=''):
    results.append({'check': label, 'ok': bool(ok), 'detail': detail}); print(('PASS' if ok else 'FAIL'), '-', label, detail)

def login(d, pseudo):
    d.get(BASE + '/auth/logout'); time.sleep(0.5); d.get(BASE + '/auth/login'); time.sleep(1)
    pw = d.find_element(By.CSS_SELECTOR, 'input[type=password]'); form = pw.find_element(By.XPATH, './ancestor::form')
    f = [e for e in form.find_elements(By.CSS_SELECTOR, 'input') if e.get_attribute('type') in ('text', 'tel', 'email', None, '') and e.is_displayed()]
    f[0].send_keys(pseudo); pw.send_keys(PW)
    b = [x for x in form.find_elements(By.CSS_SELECTOR, 'button, input[type=submit]') if x.is_displayed()][-1]
    d.execute_script('arguments[0].click()', b); time.sleep(2.5)

def videos(d):
    return d.execute_script("""return Array.from(document.querySelectorAll('video')).map(v => ({
        w: v.videoWidth, h: v.videoHeight, ready: v.readyState, paused: v.paused, t: v.currentTime,
        tracks: v.srcObject ? v.srcObject.getTracks().map(t => t.kind + ':' + t.readyState) : [], muted: v.muted,
        id: v.id || v.className || ''}))""")

def shot(d, name):
    d.execute_script("document.querySelectorAll('[id*=install], [class*=install-modal]').forEach(e=>{ if(getComputedStyle(e).position==='fixed' && e.offsetHeight>200) e.style.display='none'; });")
    d.save_full_page_screenshot(f'{SHOTS}/{name}.png')

A = B = None
try:
    A = driver('owner'); B = driver('guest')
    login(A, 'demomembre'); login(B, 'demoacheteur')
    A.get(BASE + '/konferans/'); time.sleep(1.5)
    A.set_script_timeout(30)
    created = A.execute_async_script("""const cb = arguments[arguments.length - 1];
        fetch('/konferans/create_room', {method: 'POST', headers: {'Content-Type': 'application/json'},
              body: JSON.stringify({room_name: 'Culte video test', access_mode: 'open'})})
          .then(r => r.json()).then(cb).catch(e => cb({success: false, error: String(e)}));""")
    print('create_room ->', {k: created.get(k) for k in ('success', 'room_code', 'room_id', 'error')})
    check('owner creates a Konferans room', created.get('success') and created.get('room_code'))
    code = created['room_code']
    A.get(f'{BASE}/konferans/room/{code}'); time.sleep(4); shot(A, 'visio_01_proprietaire_salle')
    B.get(f'{BASE}/konferans/room/{code}'); time.sleep(4); shot(B, 'visio_02_invite_salle')
    for d, who in ((A, 'owner'), (B, 'guest')):
        print(who, 'page title:', d.title, '| url:', d.current_url.replace(BASE, ''))
        print(who, 'libs:', d.execute_script("return {io: typeof io, SimplePeer: typeof SimplePeer}"))
    # wait for the call to be established
    deadline = time.time() + 45; stateA = stateB = []
    while time.time() < deadline:
        stateA, stateB = videos(A), videos(B)
        remoteA = [v for v in stateA if v['w'] > 0 and v['ready'] >= 2]
        remoteB = [v for v in stateB if v['w'] > 0 and v['ready'] >= 2]
        if len(remoteA) >= 2 and len(remoteB) >= 2: break
        time.sleep(2)
    print('owner videos:', json.dumps(stateA)[:600]); print('guest videos:', json.dumps(stateB)[:600])
    check('owner sees 2 live video streams (self + remote)', len([v for v in stateA if v['w'] > 0 and v['ready'] >= 2]) >= 2)
    check('guest sees 2 live video streams (self + remote)', len([v for v in stateB if v['w'] > 0 and v['ready'] >= 2]) >= 2)
    t0 = [v['t'] for v in videos(B)]; time.sleep(2.5); t1 = [v['t'] for v in videos(B)]
    check('frames keep advancing on the guest side (the call is live, not frozen)', any(b > a + 1.0 for a, b in zip(t0, t1)), f'{t0} -> {t1}')
    tr = B.execute_script("return Array.from(document.querySelectorAll('video')).flatMap(v => v.srcObject ? v.srcObject.getTracks().map(t=>t.kind) : [])")
    check('guest receives both audio and video tracks', 'video' in tr and 'audio' in tr, str(tr))
    shot(A, 'visio_03_proprietaire_appel_etabli'); shot(B, 'visio_04_invite_appel_etabli')
    txtA, txtB = A.find_element(By.TAG_NAME, 'body').text, B.find_element(By.TAG_NAME, 'body').text
    check('participants are shown by their ACCOUNT names, not all as "Envite"',
          all(n in txtB and n in txtA for n in ('Demomembre', 'Demoacheteur')) and 'Envite (Ou)' not in txtB,
          f"guest sees: {[n for n in ('Demomembre', 'Demoacheteur', 'Envite') if n in txtB]}")
    # chat message from the guest must reach the owner (Socket.IO path inside the call)
    sent = B.execute_script("""var i = document.getElementById('chatInput'); if (!i) return false; i.value = 'Bonjou depi envite a';
        var b = i.parentElement.querySelector('button') || document.querySelector('#chatSendBtn, .konf-chat-send');
        if (b) { b.click(); return 'button'; } i.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', keyCode: 13, bubbles: true})); return 'enter';""")
    time.sleep(3)
    check('a chat message sent by the guest appears on the owner screen', 'Bonjou depi envite a' in A.execute_script("var c=document.getElementById('chatContainer'); return c ? c.innerText : ''"), f'send via {sent}')
    shot(A, 'visio_05_proprietaire_chat_recu')
    # the guest leaves: the owner's participant list must drop him
    B.get(BASE + '/'); time.sleep(5)
    nA = len([v for v in videos(A) if v['w'] > 0])
    check('when the guest leaves, the owner no longer shows the remote video', nA <= 1, f'video tiles on owner: {nA}')
    shot(A, 'visio_06_proprietaire_apres_depart')
finally:
    for d in (A, B):
        try: d.quit()
        except Exception: pass
json.dump(results, open(f'{SHOTS}/visio_results.json', 'w'), indent=1)
print(f"\n{sum(r['ok'] for r in results)}/{len(results)} video-call checks passed")
