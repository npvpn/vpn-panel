import asyncio

from fastapi import APIRouter, Depends

from app.db.base import SessionLocal
from app.models.managed_routes import RouteCommand, RouteInventory
from app.routers.haproxy_pilot import pilot_operator
from app.services.managed_routes import ManagedRoutes
from app.utils.concurrency import get_xray_executor

router: APIRouter = APIRouter(tags=["Node"], prefix="/api/node")


@router.get("/{node_id}/routes", response_model=RouteInventory)
async def route_status(node_id: int, _: str = Depends(pilot_operator)):
    return await asyncio.get_running_loop().run_in_executor(
        get_xray_executor(), ManagedRoutes(SessionLocal, node_id).status
    )


@router.post("/{node_id}/routes", response_model=RouteInventory)
async def apply_route(node_id: int, command: RouteCommand, operator: str = Depends(pilot_operator)):
    return await asyncio.get_running_loop().run_in_executor(
        get_xray_executor(), ManagedRoutes(SessionLocal, node_id).apply, command, operator
    )
