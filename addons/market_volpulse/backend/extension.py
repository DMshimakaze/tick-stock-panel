"""TSP extension v1 entry point. Startup schedules work on the host's single event loop."""
from pathlib import Path

from fastapi import APIRouter, HTTPException, Path as PathParam, Response

from .bridge import REQUEST_ID, Command
from .worker import Worker

EXTENSION_ID = 'market.volpulse'
EXTENSION_API_VERSION = 1
_worker = None


def setup(registrar):
    router = APIRouter(prefix='/api/extensions/market.volpulse/v1')

    @router.get('/status')
    async def status():
        return dict(api_version=1, **(_worker.status if _worker else {'state': 'STARTING'}))

    @router.get('/view')
    async def view():
        return Response(_worker.view_json if _worker and _worker.view_json else 'null',
                        media_type='application/json')

    @router.post('/commands', status_code=202)
    async def command(body: Command):
        if _worker is None or _worker.status['state'] != 'RUNNING':
            raise HTTPException(503, '量能后台尚未就绪')
        try:
            _worker.exchange.submit(body.model_dump(exclude_none=True), _worker.clock())
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        return {'request_id': body.request_id}

    @router.get('/receipts/{request_id}')
    async def receipt(request_id: str = PathParam(pattern=REQUEST_ID)):
        return _worker.exchange.receipt(request_id, _worker.clock()) if _worker else None

    registrar.include_router(router)


def startup(context):
    global _worker
    if _worker is None or _worker.task.done():
        _worker = Worker(Path(context.data_dir) / 'user_data' / 'market_volpulse')
        _worker.start()
