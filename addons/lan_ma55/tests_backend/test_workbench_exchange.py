import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from uuid import uuid4

import pytest

from addons.lan_ma55.backend import runtime, workbench_bridge
from addons.lan_ma55.backend.native15_owner import NativeOwner
from addons.lan_ma55.backend.workbench_bridge import COMMAND_SLOTS, WorkbenchBridge


def request(client_id=None, **args):
    return dict(client_id=client_id or str(uuid4()), request_id=str(uuid4()),
                request_ms=100_000, payload_json=json.dumps(args))


def test_concurrent_windows_keep_separate_receipts_and_expire(tmp_path, monkeypatch):
    clock = [100]
    monkeypatch.setattr(workbench_bridge, "time", lambda: clock[0])
    focus = SimpleNamespace(lookup=lambda args, _day: args)
    with NativeOwner(tmp_path / "state.sqlite3") as owner:
        bridge = WorkbenchBridge(owner, focus, None)
        commands = [request(window=i) for i in range(COMMAND_SLOTS)]
        with ThreadPoolExecutor(4) as executor:
            slots = list(executor.map(lambda row: bridge.submit("members", row), commands))
        assert len(set(slots)) == len(commands)
        with pytest.raises(ValueError, match="会话已满"):
            bridge.submit("members", request())
        assert bridge.submit("members", commands[0]) == slots[0]
        with pytest.raises(ValueError, match="标识已使用"):
            bridge.submit("members", dict(commands[0], payload_json="{}"))
        bridge.consume(None, [], {}, [])
        for i, (slot, row) in enumerate(zip(slots, commands, strict=True)):
            assert json.loads(bridge.receipt(slot, row["client_id"], row["request_id"],
                                             row["request_ms"])["payload_json"]) == {"window": i}
        assert bridge.receipt(slots[0], commands[1]["client_id"], commands[0]["request_id"], 100_000) is None
        clock[0] += 90
        assert bridge.receipt(slots[0], commands[0]["client_id"], commands[0]["request_id"], 100_000) is None
        with pytest.raises(ValueError, match="过期"):
            bridge.submit("members", commands[0])


def test_edit_replay_after_restart_does_not_repeat_owner_action(tmp_path, monkeypatch):
    monkeypatch.setattr(workbench_bridge, "time", lambda: 100)
    calls = []

    def edit(action, *_args, **_kwargs):
        calls.append(action)
        return {"ok": True}

    focus = SimpleNamespace(edit=edit, view=lambda _day: {})
    path = tmp_path / "state.sqlite3"
    command = request(action="refresh")
    with NativeOwner(path) as owner:
        bridge = WorkbenchBridge(owner, focus, None)
        bridge.submit("edit", command)
        bridge.consume(None, [], {}, [])
    with NativeOwner(path) as owner:
        bridge = WorkbenchBridge(owner, focus, None)
        # Another client can reserve the old slot after startup.
        bridge.submit("edit", request(action="estimate"))
        scope = bridge.submit("edit", command)
        assert scope == "edit-1"
        bridge.consume(None, [], {}, [])
        reply = bridge.receipt(scope, command["client_id"], command["request_id"], command["request_ms"])
        assert json.loads(reply["payload_json"])["ok"] is True
    assert calls == ["refresh", "estimate"]


def test_nonempty_frozen_history_keeps_the_command_identity(tmp_path, monkeypatch):
    monkeypatch.setattr(workbench_bridge, "time", lambda: 100)
    monkeypatch.setattr(workbench_bridge, "read_page", lambda *_, **_kw: {
        "total": 1, "rows": [{"symbol": "600000.SH", "confirmed_at": "2026-11-27 15:00:00"}],
    })
    with NativeOwner(tmp_path / "state.sqlite3") as owner:
        bridge = WorkbenchBridge(owner, None, None)
        command = request(offset=0)
        scope = bridge.submit("history", command)
        bridge.consume(None, [], {}, [])
        reply = bridge.receipt(scope, command["client_id"], command["request_id"], command["request_ms"])
        assert json.loads(reply["payload_json"]) == {"total": 1, "rows": [
            {"symbol": "600000.SH", "confirmed_at": "2026-11-27 15:00:00", "name": None},
        ]}


def test_stage_changes_are_coalesced_without_delaying_results_or_shutdown(tmp_path, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(runtime, "monotonic", lambda: clock[0])
    worker = runtime.Worker(SimpleNamespace(data_dir=tmp_path), {"api_base": "http://localhost"})
    try:
        worker.publish_runtime()
        startup = worker.runtime_view
        for tick in range(1, 50):
            clock[0] = 100 + tick / 10
            worker.report(phase="ANALYZING" if tick % 2 else "QUOTA_WAIT")
            worker.publish_runtime()
        assert worker.runtime_view is startup
        clock[0] = 105
        worker.report(phase="QUOTA_WAIT")
        worker.publish_runtime()
        waiting = worker.runtime_view
        assert waiting["phase"] == "QUOTA_WAIT"
        clock[0] = 114.9
        worker.publish_runtime()
        assert worker.runtime_view is waiting
        clock[0] = 115
        worker.publish_runtime()
        assert worker.runtime_view is not waiting
        clock[0] = 115.1
        worker.published_view = dict(id="new-result", scope=(36, 1, 620), published_ms=123)
        worker.publish_runtime()
        assert worker.runtime_view["result_id"] == "new-result"
        clock[0] = 115.15
        worker.report(phase="A", active_operation="COLLECTING_NATIVE15", active_symbols=1)
        worker.publish_runtime()
        assert worker.runtime_view["active_operation"] == "COLLECTING_NATIVE15"
        worker.publish_runtime(alive=False)
        assert worker.runtime_view["worker_alive"] is False
    finally:
        worker.http.close()
