"""Versioned Page SDK command and receipt projections serviced by the sole owner."""

import json
from threading import Lock
from time import time, time_ns

from .focus_pool import SYMBOL
from .market_grid import CAPACITY, wall
from .market_store import encoded
from .multiframe_core.multiframe import TIMEFRAMES
from .native15_owner import candidates_page
from .store import read_page

COMMAND_SLOTS = 16
COMMAND_LEASE_MS = 90_000
ID_PATTERN = r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
SLOT_PATTERN = r"^(edit|chart|history|members)-(?:[0-9]|1[0-5])$"


def focus_view(focus, market_day):
    return dict(focus.view(market_day), asof_us=time_ns() // 1000)


class WorkbenchBridge:
    def __init__(self, owner, focus, observations):
        self.owner, self.focus, self.observations = owner, focus, observations
        self.lock = Lock()
        self.commands = {}
        self.replies = {}
        self.previews = {}
        self.edits = {}
        for i in range(COMMAND_SLOTS):
            scope = f"edit-{i}"
            if reply := owner.meta(f"focus_command_receipt.{scope}"):
                self.edits[(reply["client_id"], reply["request_id"])] = reply

    def submit(self, kind, request):
        now = int(time() * 1000)
        if not 0 <= now - request["request_ms"] < COMMAND_LEASE_MS:
            raise ValueError("工作台请求已过期")
        slots = [f"{kind}-{i}" for i in range(COMMAND_SLOTS)]
        with self.lock:
            active = {slot: row for slot in slots
                      if (row := self.commands.get(slot)) and now - row["request_ms"] < COMMAND_LEASE_MS}
            scope = next((slot for slot, row in active.items() if row["client_id"] == request["client_id"]), None)
            if scope is None:
                scope = next((slot for slot in slots if slot not in active), None)
            if scope is None:
                raise ValueError("工作台会话已满，请稍后重试")
            row = dict(request, scope=scope)
            if prior := active.get(scope):
                if prior["request_id"] == row["request_id"]:
                    if prior != row:
                        raise ValueError("工作台请求标识已使用")
                    return scope
                if prior["request_ms"] > row["request_ms"]:
                    raise ValueError("工作台请求已被更新")
            self.commands[scope] = row
            self.replies.pop(scope, None)
            return scope

    def receipt(self, scope, client_id, request_id, request_ms):
        if not 0 <= int(time() * 1000) - request_ms < COMMAND_LEASE_MS:
            return None
        with self.lock:
            reply = self.replies.get(scope)
        if reply and (reply["client_id"], reply["request_id"], reply["request_ms"]) == (
            client_id, request_id, request_ms,
        ):
            return reply

    def consume(self, market_day, sessions, schedules, weeks):
        with self.lock:
            rows = [row for scope, row in self.commands.items() if scope not in self.replies]
        ordered = sorted(rows, key=lambda row: not row["scope"].startswith("edit-"))
        for row in ordered:
            scope, request_ms = row["scope"], row["request_ms"]
            if not 0 <= int(time() * 1000) - request_ms < COMMAND_LEASE_MS:
                continue
            with self.lock:
                if self.commands[scope] is not row:
                    continue
            kind = scope.split("-", 1)[0]
            identity = (row["client_id"], row["request_id"])
            if kind == "edit":
                # After a restart the same client can receive a different slot.
                prior = self.edits.get(identity)
                if prior is not None:
                    with self.lock:
                        if self.commands[scope] is row:
                            self.replies[scope] = dict(prior, scope=scope, request_ms=request_ms)
                    continue
            try:
                args = json.loads(row["payload_json"])
                if not isinstance(args, dict):
                    raise ValueError("INVALID_COMMAND")
                if kind == "edit":
                    action = args.get("action")
                    if action not in ("save", "refresh", "preview", "estimate"):
                        raise ValueError("INVALID_COMMAND")
                    migration = {key: args[key] for key in ("migration", "confirm_migration") if key in args}
                    preview = self.previews.get(scope)
                    confirmation = (preview[2] if preview and preview[:2] ==
                                    (identity[0], args.get("preview_id")) else None)
                    result = self.focus.edit(action, args.get("expected_revision"), args.get("run"), market_day,
                                             selection=args.get("selection"), preferences=args.get("preferences"),
                                             confirmation=confirmation, **migration)
                    updated = result.pop("_confirmation", None)
                    if updated is not None:
                        self.previews[scope] = (identity[0], identity[1], updated)
                        result.get("preview", result)["preview_id"] = identity[1]
                    if (action in ("save", "refresh") and result["ok"]) or result.get("error") == "SCOPE_CONFLICT":
                        result["focus"] = focus_view(self.focus, market_day)
                elif kind == "members":
                    result = self.focus.lookup(args, market_day)
                elif kind == "history":
                    offset = args.get("offset", 0)
                    if type(offset) is not int or offset < 0:
                        raise ValueError("INVALID_HISTORY_PAGE")
                    result = read_page(self.owner.market.path, "events", limit=50, offset=offset)
                    names = self.owner.archive_market.universe({event["symbol"] for event in result["rows"]})
                    for event in result["rows"]:
                        event["name"] = names.get(event["symbol"], {}).get("name")
                else:
                    result = self.chart(args, sessions, schedules, weeks)
            except (KeyError, TypeError, ValueError):
                result = dict(ok=False, error="INVALID_COMMAND")
            reply = dict(scope=scope, client_id=identity[0], request_id=identity[1],
                         request_ms=request_ms, payload_json=encoded(result))
            if kind == "edit":
                with self.owner.conn:
                    self.owner.set_meta(f"focus_command_receipt.{scope}", reply)
                self.edits[identity] = reply
                if len(self.edits) > 4 * COMMAND_SLOTS:
                    del self.edits[next(iter(self.edits))]
            with self.lock:
                if self.commands[scope] is row:
                    self.replies[scope] = reply

    def chart(self, args, sessions, schedules, weeks):
        symbol, timeframe = args.get("symbol"), args.get("timeframe")
        source = args.get("source", "focus")
        if not isinstance(symbol, str) or not SYMBOL.fullmatch(symbol) or timeframe not in TIMEFRAMES:
            raise ValueError("INVALID_CHART")
        anchor = str(wall(args["anchor"])) if args.get("anchor") else None
        if source == "focus":
            if symbol not in self.focus.snapshot["members"]:
                return dict(symbol=symbol, timeframe=timeframe, bars=[], events=[], status="OUTSIDE_FOCUS")
            return self.observations.chart(symbol, timeframe, sessions, schedules, weeks,
                                           anchor_event=anchor, event_id=args.get("eventId"))
        if source not in ("archive", "native") or timeframe not in CAPACITY:
            return dict(symbol=symbol, timeframe=timeframe, bars=[], events=[], status="LEGACY_PERIOD_UNAVAILABLE")
        store = self.owner.archive_market if source == "archive" else self.owner.market
        target = schedules["15m"][-1] if schedules["15m"] else None
        if anchor and target:
            # The old event clock remains the anchor even when the default window
            # has rolled far past the frozen confirmation.
            target = min(anchor, target)
        if not target:
            return dict(symbol=symbol, timeframe=timeframe, bars=[], events=[], status="WAITING_INPUT")
        series = store.read(symbol, timeframe, target, limit=250, connection=self.owner.conn, chart=True)
        bars = series["bars"]
        kwargs = dict(symbol=symbol, start=bars[0]["timestamp"], end=bars[-1]["timestamp"]) if bars else None
        events = []
        if kwargs and timeframe == "15m":
            events = (read_page(store.path, "events", limit=200, **kwargs)["rows"] if source == "archive"
                      else candidates_page(store.path, limit=200, **kwargs)["rows"])
            events = [dict(event, at=event["confirmed_at"]) for event in events]
        return dict(symbol=symbol, timeframe=timeframe, name=series.get("name"), bars=bars,
                    events=events, status=series.get("state"), expected_end=target,
                    asof=bars[-1]["timestamp"] if bars else None, tick=series.get("raw_tick"),
                    basis=series.get("price_basis"), source=source)
