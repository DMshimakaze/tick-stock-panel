from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import extension
from backend.bridge import COMMAND_LIMIT, PageExchange
from backend.worker import Worker


def history(now, i=0):
    return dict(kind='history', request_id=f'{i:032x}', sent_at=int(now.timestamp() * 1000), day='2026-11-26')


def test_two_windows_and_replayed_commands_get_their_own_receipts():
    now = datetime.now(timezone.utc)
    exchange = PageExchange()
    commands = [history(now, i) for i in range(COMMAND_LIMIT)]
    for command in commands:
        exchange.submit(command, now)
    exchange.submit(commands[0].copy(), now)
    with pytest.raises(ValueError, match='标识已使用'):
        exchange.submit(dict(commands[0], day='2026-11-25'), now)
    with pytest.raises(ValueError, match='请求已满'):
        exchange.submit(history(now, COMMAND_LIMIT), now)
    for i, command in enumerate(commands):
        assert exchange.pending(now) is command
        exchange.finish(command, {'result': i})
    for i, command in enumerate(commands):
        assert exchange.receipt(command['request_id'], now) == {'result': i}
    later = now + timedelta(seconds=46)
    assert exchange.pending(later) is None
    assert exchange.receipt(commands[0]['request_id'], later) is None
    with pytest.raises(ValueError, match='已过期'):
        exchange.submit(commands[0], later)
    exchange.submit(history(later, COMMAND_LIMIT), later)
    assert len(exchange.records) == 1


def test_namespace_routes_validate_commands_without_opening_sqlite(tmp_path, monkeypatch):
    worker = Worker(tmp_path)
    app = FastAPI()
    extension.setup(app)
    client = TestClient(app)
    prefix = '/api/extensions/market.volpulse/v1'
    command = history(worker.clock())
    monkeypatch.setattr(extension, '_worker', worker)
    assert client.post(f'{prefix}/commands', json=command).status_code == 503
    worker._status(state='RUNNING')
    assert client.get(f'{prefix}/view').json() is None
    assert client.post(f'{prefix}/commands', json=dict(command, day='bad date')).status_code == 422
    assert client.post(f'{prefix}/commands', json=command).status_code == 202
    assert client.get(f'{prefix}/receipts/{command["request_id"]}').json() is None
    assert client.get(f'{prefix}/receipts/bad').status_code == 422
    assert not list(tmp_path.iterdir())
