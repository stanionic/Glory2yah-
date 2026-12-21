import json, sys, time
from selenium import webdriver
from selenium.webdriver.firefox.options import Options
from selenium.webdriver.firefox.service import Service
from selenium.webdriver.common.by import By

BASE = 'http://127.0.0.1:5100'
opts = Options(); opts.add_argument('-headless'); opts.binary_location = '/tmp/ffenv/bin/firefox'
opts.set_preference('general.useragent.override',
    'Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Mobile Safari/537.36')
drv = webdriver.Firefox(options=opts, service=Service('/tmp/ffenv/bin/geckodriver', log_output='/tmp/gecko.log'))
drv.set_window_size(390, 900)
drv.set_page_load_timeout(40)
results = []

def check(name, path, shot):
    drv.get(BASE + path); time.sleep(1.2)
    info = drv.execute_script("""return {title: document.title, vw: window.innerWidth,
        sw: document.documentElement.scrollWidth, cw: document.documentElement.clientWidth,
        svgs: document.querySelectorAll('svg').length, text: document.body.innerText.slice(0, 160)}""")
    info.update(name=name, path=path, url=drv.current_url.replace(BASE, ''),
                overflow=info['sw'] > info['cw'] + 1)
    drv.save_screenshot(f'/tmp/shots/{shot}.png')
    results.append(info)

def login(pseudo, password):
    drv.get(BASE + '/auth/login'); time.sleep(1)
    pw = drv.find_element(By.CSS_SELECTOR, 'input[type=password]')
    form = pw.find_element(By.XPATH, './ancestor::form')
    fields = [e for e in form.find_elements(By.CSS_SELECTOR, 'input') if e.get_attribute('type') in ('text', 'tel', 'email', None, '') and e.is_displayed()]
    fields[0].send_keys(pseudo); pw.send_keys(password)
    btn = [b for b in form.find_elements(By.CSS_SELECTOR, 'button, input[type=submit]') if b.is_displayed()][-1]
    drv.execute_script('arguments[0].click()', btn); time.sleep(2.5)
    return drv.current_url.replace(BASE, '')

try:
    check('Accueil (anonyme)', '/', '01_home')
    check('Inscription', '/auth/register', '02_register')
    check('Connexion', '/auth/login', '03_login')
    check('GADE TV (anonyme)', '/tv', '04_tv')
    after = login('browserseller', 'Browser-Test-Pass-123'); print('login seller ->', after)
    check('Performance pub (vendeur)', '/auth/ads/performance', '05_ads_perf')
    check('GADE TV (connecte, 0 Gkach OK)', '/tv', '06_tv_in')
    check('Konferans', '/konferans/', '07_konferans')
    drv.get(BASE + '/auth/logout'); time.sleep(1)
    after = login('browseradmin', 'Browser-Test-Pass-123'); print('login admin ->', after)
    check('Finances admin', '/admin/finance', '08_finance')
    check('Parrains suspects (JSON)', '/admin/fraud/suspicious-referrers', '09_fraud')
finally:
    drv.quit()
print(json.dumps(results, ensure_ascii=False, indent=1))
