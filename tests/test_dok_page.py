"""DOK (health assistant) page: must show DOK (not the home page), be styled, escape output, and work with CSRF on."""
import os
import re
import sys
import uuid

import pytest

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('SECRET_KEY', 'dok-page-tests-secret')
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import create_app, db, limiter


@pytest.fixture()
def app():
    a = create_app('testing')
    a.config['WTF_CSRF_ENABLED'] = True
    prev = limiter.enabled
    limiter.enabled = False
    yield a
    limiter.enabled = prev
    with a.app_context():
        db.session.remove()
        db.drop_all()


def test_dok_route_renders_the_dok_page_not_the_home_page(app):
    page = app.test_client().get('/dok/').get_data(as_text=True)
    assert '/dok/analyze' in page and 'Asistan Sante' in page
    assert 'KREYE PIBLISITE' not in page                 # a marker of the HOME page (it used to be served here)


def test_dok_stylesheet_exists(app):
    c = app.test_client()
    page = c.get('/dok/').get_data(as_text=True)
    hrefs = re.findall(r'<link[^>]+rel="stylesheet"[^>]+href="([^"]+)"', page)
    dok_css = [h for h in hrefs if 'style.css' in h and 'dok' in h]
    assert dok_css, hrefs
    assert c.get(dok_css[0]).status_code == 200


def test_generated_text_is_escaped_before_it_is_injected(app):
    page = app.test_client().get('/dok/').get_data(as_text=True)
    assert ".replace(/</g, '&lt;')" in page and ".replace(/&/g, '&amp;')" in page


def test_analysis_works_with_csrf_on_and_is_refused_without_the_token(app):
    c = app.test_client()
    page = c.get('/dok/').get_data(as_text=True)
    token = re.search(r"var token = '([^']+)'", page).group(1)          # shipped by the CSRF fetch guard
    body = {'symptoms': 'Mwen gen maltèt ak lafyèv depi de jou'}
    refused = c.post('/dok/analyze', json=body)
    assert not (refused.is_json and refused.get_json().get('response'))
    ok = c.post('/dok/analyze', json=body, headers={'X-CSRFToken': token})
    data = ok.get_json()
    assert ok.status_code == 200 and data and not data.get('error')
    r = data['response']                                      # {'icon', 'level', 'response', 'warning'}
    assert r['level'] and r['response']
    assert 'ranplase konsiltasyon ak yon doktè' in r['warning']        # clear medical limit shown to the user
    assert 'doktè' in r['response'].lower() or 'pwofesyonèl sante' in r['response'].lower()
