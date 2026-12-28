"""Regression tests for SECRET_KEY boot races and SQLite busy timeout."""
import os
import tempfile
import threading

# Boot the package in testing mode against a throwaway instance dir BEFORE
# importing app.* so these tests can never touch the real dev database.
os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('INSTANCE_DIR', tempfile.mkdtemp(prefix='g2y-secret-test-'))

import app.config as app_config


def _isolate(monkeypatch, tmp_path):
    monkeypatch.delenv('SECRET_KEY', raising=False)
    inst = tmp_path / 'inst'
    monkeypatch.setenv('INSTANCE_DIR', str(inst))
    monkeypatch.chdir(tmp_path)
    return inst


def test_env_secret_key_takes_priority(monkeypatch, tmp_path):
    inst = _isolate(monkeypatch, tmp_path)
    monkeypatch.setenv('SECRET_KEY', 'from-env-secret')
    key, source = app_config._load_secret_key()
    assert key == 'from-env-secret'
    assert source == 'env:SECRET_KEY'
    assert not (inst / '.flask_secret_key').exists()


def test_existing_secret_file_is_reused(monkeypatch, tmp_path):
    inst = _isolate(monkeypatch, tmp_path)
    inst.mkdir(parents=True, exist_ok=True)
    (inst / '.flask_secret_key').write_text('persisted-key\n', encoding='utf-8')
    key, source = app_config._load_secret_key()
    assert key == 'persisted-key'
    assert source == 'file:inst/.flask_secret_key'
    assert (inst / '.flask_secret_key').read_text(encoding='utf-8').strip() == 'persisted-key'


def test_parallel_first_boot_converges_on_one_secret_key(monkeypatch, tmp_path):
    inst = _isolate(monkeypatch, tmp_path)
    thread_count = 16
    barrier = threading.Barrier(thread_count)
    results = []
    lock = threading.Lock()

    def worker():
        barrier.wait()
        key, source = app_config._load_secret_key()
        with lock:
            results.append((key, source))

    threads = [threading.Thread(target=worker) for _ in range(thread_count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert len(results) == thread_count
    keys = {k for k, _ in results}
    assert len(keys) == 1, keys
    key = next(iter(keys))
    assert len(key) == 64
    assert all(source == 'file:inst/.flask_secret_key' for _, source in results)
    assert (inst / '.flask_secret_key').read_text(encoding='utf-8').strip() == key
    leftovers = [p.name for p in inst.iterdir() if p.name != '.flask_secret_key']
    assert leftovers == []


def test_empty_legacy_secret_file_is_repaired_once(monkeypatch, tmp_path):
    inst = _isolate(monkeypatch, tmp_path)
    inst.mkdir(parents=True, exist_ok=True)
    secret_path = inst / '.flask_secret_key'
    secret_path.write_text('   \n', encoding='utf-8')

    thread_count = 12
    barrier = threading.Barrier(thread_count)
    results = []
    lock = threading.Lock()

    def worker():
        barrier.wait()
        key, source = app_config._load_secret_key()
        with lock:
            results.append((key, source))

    threads = [threading.Thread(target=worker) for _ in range(thread_count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert len(results) == thread_count
    keys = {k for k, _ in results}
    assert len(keys) == 1
    key = next(iter(keys))
    assert secret_path.read_text(encoding='utf-8').strip() == key
    assert not (inst / '.flask_secret_key.lock').exists()
    leftovers = [p.name for p in inst.iterdir() if p.name != '.flask_secret_key']
    assert leftovers == []


def test_publish_falls_back_when_hardlinks_are_unavailable(monkeypatch, tmp_path):
    inst = _isolate(monkeypatch, tmp_path)
    inst.mkdir(parents=True, exist_ok=True)
    secret_path = inst / '.flask_secret_key'

    def no_link(src, dst):
        raise OSError(1, 'hard links not supported')

    monkeypatch.setattr(os, 'link', no_link)

    first = app_config._publish_secret_key(str(secret_path), 'fallback-key')
    assert first == 'fallback-key'
    assert secret_path.read_text(encoding='utf-8').strip() == 'fallback-key'
    second = app_config._publish_secret_key(str(secret_path), 'other-key')
    assert second == 'fallback-key'


def test_sqlite_engine_options_wait_for_write_lock():
    opts = app_config._engine_options_for('sqlite:///example.db')
    assert opts['connect_args']['timeout'] == 30
