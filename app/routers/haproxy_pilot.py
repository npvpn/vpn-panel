import asyncio

from fastapi import APIRouter, Depends, Request
from starlette.concurrency import run_in_threadpool

from app.db import GetDB
from app.db.base import SessionLocal
from app.db.request_admission import db_request_slot
from app.models.admin import Admin, oauth2_scheme
from app.models.haproxy_pilot import PilotCommand, PilotView
from app.services.haproxy_pilot import PilotService
from app.utils.concurrency import get_xray_executor

router: APIRouter = APIRouter(tags=["Node"], prefix="/api/node")


def _pilot_operator(token: str) -> str:
    with GetDB() as db:
        return Admin.check_sudo_admin(db=db, token=token).username


async def pilot_operator(request: Request, token: str = Depends(oauth2_scheme)) -> str:
    # These async routes use only the operator name during node RPC. Release
    # both the connection and admission before entering the Xray executor.
    async with db_request_slot(connection=request):
        return await run_in_threadpool(_pilot_operator, token)


@router.get("/{node_id}/haproxy-pilot", response_model=PilotView)
async def pilot_status(node_id: int, _: str = Depends(pilot_operator)):
    service = PilotService(SessionLocal, node_id)
    return await asyncio.get_running_loop().run_in_executor(get_xray_executor(), service.status)


@router.post("/{node_id}/haproxy-pilot", response_model=PilotView)
async def pilot_apply(node_id: int, command: PilotCommand, operator: str = Depends(pilot_operator)):
    service = PilotService(SessionLocal, node_id)
    return await asyncio.get_running_loop().run_in_executor(get_xray_executor(), service.apply, command, operator)
