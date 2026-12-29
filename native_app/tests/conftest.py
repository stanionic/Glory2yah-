import sys
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent
NATIVE_DIR = TESTS_DIR.parent
for path in (str(NATIVE_DIR), str(TESTS_DIR)):
    if path not in sys.path:
        sys.path.insert(0, path)

from fakes import FakeBackend, FakeSession  # noqa: E402
from g2y_native.api import G2YClient  # noqa: E402
from g2y_native.config import NativeConfig  # noqa: E402
from g2y_native.store import LocalStore  # noqa: E402
from g2y_native.sync import SyncEngine  # noqa: E402


@pytest.fixture
def config(tmp_path):
    return NativeConfig(
        server_url="http://testserver",
        data_dir=tmp_path,
        timeout=0.5,
        probe_timeout=0.3,
        probe_interval=0.2,
        sync_interval=0.5,
        page_size=20,
    )


@pytest.fixture
def store(config):
    local = LocalStore(config.db_path)
    yield local
    local.close()


@pytest.fixture
def backend():
    return FakeBackend()


@pytest.fixture
def session(backend):
    return FakeSession(backend)


@pytest.fixture
def client(config, store, session):
    return G2YClient(config, store, session=session)


@pytest.fixture
def engine(client, store, config):
    return SyncEngine(client, store, config)
