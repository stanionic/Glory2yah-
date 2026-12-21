"""Relay robustness: stopping must never hang on a stalled ffmpeg, and keys never leak in errors."""
import io
import os
import subprocess
import sys
import threading
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from konferans import stream_relay as sr


class FakeStdin:
    """write() blocks like a full pipe to a stalled ffmpeg, until the process is killed."""
    def __init__(self, proc):
        self.proc = proc

    def write(self, data):
        self.proc.blocked.set()
        self.proc.unblock.wait(timeout=30)
        raise BrokenPipeError('ffmpeg is gone')

    def flush(self):
        pass

    def close(self):
        pass


class FakeProc:
    def __init__(self, stubborn=False, stderr=b''):
        self.blocked = threading.Event()
        self.unblock = threading.Event()
        self.stubborn = stubborn
        self.terminated = self.killed = False
        self.waited_after_kill = False
        self.stdin = FakeStdin(self)
        self.stderr = io.BytesIO(stderr)

    def poll(self):
        return None if not (self.terminated or self.killed) else 0

    def terminate(self):
        self.terminated = True
        if not self.stubborn:
            self.unblock.set()

    def kill(self):
        self.killed = True
        self.unblock.set()

    def wait(self, timeout=None):
        if self.stubborn and not self.killed:
            raise subprocess.TimeoutExpired('ffmpeg', timeout)
        if self.killed:
            self.waited_after_kill = True
        return 0


@pytest.fixture(autouse=True)
def clean_registry():
    yield
    with sr._registry_lock:
        for b in list(sr._broadcasters.values()):
            if b.proc is not None:
                b.proc.unblock.set()
        sr._broadcasters.clear()


def _start(monkeypatch, proc):
    monkeypatch.setattr(sr, '_ffmpeg_binary', lambda: 'ffmpeg')
    monkeypatch.setattr(sr, 'validate_ingest_url', lambda url: (True, None))
    monkeypatch.setattr(sr.subprocess, 'Popen', lambda *a, **k: proc)
    ok, err, _ = sr.start_broadcaster('room-1', 'rtmp://a.example.com/live', 'KEY12345')
    assert ok, err


def test_stop_does_not_hang_when_ffmpeg_stalls_on_a_write(monkeypatch):
    proc = FakeProc()
    _start(monkeypatch, proc)
    feeder = threading.Thread(target=lambda: sr.feed_chunk('room-1', b'x' * 1000), daemon=True)
    feeder.start()
    assert proc.blocked.wait(timeout=3)                    # feed() is stuck writing, holding the lock
    stopper = threading.Thread(target=lambda: sr.stop_broadcaster('room-1'), daemon=True)
    t0 = time.time()
    stopper.start()
    stopper.join(timeout=8)
    assert not stopper.is_alive(), 'stop_broadcaster hung behind a blocked write'
    assert time.time() - t0 < 8
    assert proc.terminated
    feeder.join(timeout=3)
    assert not feeder.is_alive()


def test_stubborn_ffmpeg_is_killed_and_reaped(monkeypatch):
    proc = FakeProc(stubborn=True)
    _start(monkeypatch, proc)
    assert sr.stop_broadcaster('room-1') is True
    assert proc.killed and proc.waited_after_kill          # no zombie left behind


def test_stream_key_is_redacted_from_ffmpeg_errors():
    proc = FakeProc(stderr=b'rtmp://a.example.com/live/KEY12345: Connection refused\n')
    b = sr._StreamBroadcaster('r', 'rtmp://a.example.com/live/KEY12345')
    b.proc = proc
    b._drain_stderr()
    assert 'KEY12345' not in b.last_error and 'Connection refused' in b.last_error
