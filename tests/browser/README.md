# Real-browser smoke tests (headless Firefox, phone user agent)

Not collected by pytest (files are not named `test_*`). They drive a real browser against a
running dev server, so they check what unit tests cannot: rendering, horizontal overflow,
client-side validation and the signup/login flow.

Prerequisites: `pip install selenium`, a Firefox binary and `geckodriver`
(paths are at the top of each script: `/tmp/ffenv/bin/...`; adjust them).

1. Start the app in development on port 5100 with a single threaded worker
   (gunicorn, `--workers 1 --worker-class gthread --threads 16`, FLASK_ENV=development,
   SECRET_KEY and ADMIN_PASSWORD set).
2. `PYTHONPATH=. python tests/browser/seed_demo_data.py`   (creates browseradmin / browserseller + demo ads)
3. `python tests/browser/smoke_pages.py`   -> per page: title, overflow flag, text; PNGs in /tmp/shots
4. `python tests/browser/smoke_signup.py`  -> old example `pass123` is refused, `Mango2026` signs up and logs in

Known limit: headless Firefox cannot go below a 500 px window width, so the effective viewport is
500 px, not 390 px. Test real phones (Android Chrome, iOS Safari) before a release.
