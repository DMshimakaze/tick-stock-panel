"""Commands and receipts scoped to the VolPulse worker's event loop."""
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StringConstraints

REQUEST_ID = r'^[0-9a-f]{32}$'
COMMAND_LEASE_SECONDS = 45
COMMAND_LIMIT = 16


class Command(BaseModel):
    model_config = ConfigDict(extra='forbid')

    kind: Literal['settings', 'history']
    request_id: str = Field(pattern=REQUEST_ID)
    sent_at: int = Field(strict=True, gt=0)
    revision: int | None = Field(default=None, strict=True, ge=0)
    values: dict[Annotated[str, StringConstraints(max_length=24)], StrictInt | StrictFloat | StrictBool] | None = (
        Field(default=None, max_length=10)
    )
    day: str | None = Field(default=None, pattern=r'^\d{4}-\d{2}-\d{2}$')


def current(command, now):
    return -3 <= now.timestamp() - command['sent_at'] / 1000 <= COMMAND_LEASE_SECONDS


class PageExchange:
    def __init__(self):
        self.records = {}

    def submit(self, command, now):
        if not current(command, now):
            raise ValueError('页面请求已过期')
        self.records = {key: record for key, record in self.records.items() if current(record[0], now)}
        rid = command['request_id']
        if rid in self.records:
            if self.records[rid][0] != command:
                raise ValueError('页面请求标识已使用')
            return
        if len(self.records) >= COMMAND_LIMIT:
            raise ValueError('页面请求已满，请稍后重试')
        self.records[rid] = (command, None)

    def pending(self, now):
        return next((command for command, reply in self.records.values()
                     if reply is None and current(command, now)), None)

    def finish(self, command, reply):
        rid = command['request_id']
        record = self.records.get(rid)
        if record and record[0] is command:
            self.records[rid] = (command, reply)

    def receipt(self, request_id, now):
        record = self.records.get(request_id)
        return record[1] if record and current(record[0], now) else None
