"""Stored-XSS regression: user text must be escaped before newlines become <br>."""
import os
import re
import sys

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('SECRET_KEY', 'xss-tests-secret')
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import create_app, db

TEMPLATE = os.path.join(ROOT, 'templates', 'elearning', 'assignment_detail.html')


def _instructions_expression():
    src = open(TEMPLATE, encoding='utf-8').read()
    m = re.search(r"\{\{\s*assignment\.instructions[^}]*\}\}", src)
    assert m, 'instructions expression not found'
    return m.group(0)


def test_assignment_instructions_are_escaped_but_newlines_kept():
    app = create_app('testing')
    try:
        class A:  # minimal stand-in for the model
            instructions = 'Line 1\nLine 2 <script>alert(1)</script> <img src=x onerror=alert(2)>'
        html = app.jinja_env.from_string(_instructions_expression()).render(assignment=A)
        assert '<script>' not in html
        assert '<img' not in html
        assert '&lt;script&gt;' in html
        assert 'Line 1<br>Line 2' in html
    finally:
        with app.app_context():
            db.session.remove()
            db.drop_all()
