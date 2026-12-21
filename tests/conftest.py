"""Shared test helpers.

FakeSocket stands in for websockets.connect(): it records what the code sends and replays a fixed
list of messages, then ends the stream so the feed function returns. Tests patch it in with
`fake_ws(module, messages)` and capture what the handler emits.
"""
import json
import os

import pytest

import btcdb

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")


def load_fixture(name):
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as fh:
        return json.load(fh)


class FakeSocket:
    def __init__(self, messages):
        self.messages = [m if isinstance(m, str) else json.dumps(m) for m in messages]
        self.sent = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def send(self, payload):
        self.sent.append(payload)

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for m in self.messages:
            yield m


@pytest.fixture
def fake_ws(monkeypatch):
    """fake_ws(module, messages) -> FakeSocket; patches module.websockets.connect to return it."""
    def install(module, messages):
        sock = FakeSocket(messages)
        monkeypatch.setattr(module.websockets, "connect", lambda *a, **k: sock)
        return sock
    return install


@pytest.fixture
def db_path(tmp_path):
    """Path of a fresh, empty SQLite database (created by btcdb.connect on first use)."""
    return str(tmp_path / "data" / "btc.db")


@pytest.fixture
def con(db_path):
    c = btcdb.connect(db_path)
    yield c
    c.close()


class Recorder:
    """Callable that remembers every call's positional arguments."""
    def __init__(self):
        self.calls = []

    def __call__(self, *args):
        self.calls.append(args)


@pytest.fixture
def recorder():
    return Recorder()
