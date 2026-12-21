import time, uuid, random
from selenium import webdriver
from selenium.webdriver.firefox.options import Options
from selenium.webdriver.firefox.service import Service
from selenium.webdriver.common.by import By
BASE='http://127.0.0.1:5100'
o=Options(); o.add_argument('-headless'); o.binary_location='/tmp/ffenv/bin/firefox'
d=webdriver.Firefox(options=o, service=Service('/tmp/ffenv/bin/geckodriver', log_output='/tmp/gecko3.log')); d.set_window_size(390,900)
def fill(pw, pseudo, wa):
    d.get(BASE+'/auth/register'); time.sleep(1)
    d.find_element(By.ID,'name').send_keys('Jean Test')
    d.find_element(By.ID,'pseudo').send_keys(pseudo)
    d.find_element(By.ID,'whatsapp').send_keys(wa)
    d.find_element(By.ID,'password').send_keys(pw)
    form=d.find_element(By.ID,'password').find_element(By.XPATH,'./ancestor::form')
    btn=[b for b in form.find_elements(By.CSS_SELECTOR,'button, input[type=submit]') if b.is_displayed()][-1]
    d.execute_script('arguments[0].click()', btn); time.sleep(2.5)
    err=d.execute_script("var e=document.getElementById('passwordError'); return e? e.textContent:''")
    flash=d.execute_script("return Array.from(document.querySelectorAll('.flash, .alert, [role=alert], .toast')).map(e=>e.innerText.trim()).filter(Boolean).join(' | ')")
    return d.current_url.replace(BASE,''), err.strip(), flash[:200]
try:
    tag=uuid.uuid4().hex[:6]; n=random.randint(100000,999999)
    print('old example pass123 ->', fill('pass123','old'+tag,f'+509371{n}'))
    print('valid Mango2026     ->', fill('Mango2026','new'+tag,f'+509372{n}'))
    d.save_screenshot('/tmp/shots/10_after_signup.png')
    logged=d.execute_script("return document.body.innerText.slice(0,120)")
    print('page after signup   ->', logged.replace('\n',' | '))
finally:
    d.quit()
