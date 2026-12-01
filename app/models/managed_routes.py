from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool

from app.models.haproxy_pilot import Name, PilotTarget, Port, Revision

Mode = Literal["haproxy", "xray"]
RouteId = Annotated[int, Field(strict=True, gt=0)]
Status = Literal["active", "disabled", "pending", "error", "unknown"]


class RouteSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    entry_inbound_tag: Name
    exit_node_id: RouteId
    exit_inbound_tag: Name
    mode: Mode
    enabled: StrictBool


class RouteCommand(RouteSettings):
    operation_id: UUID
    expected_revision: Revision


class RouteState(BaseModel):
    route_id: RouteId
    revision: Revision
    enabled: StrictBool
    listen_address: str | None
    listen_port: Port | None
    destination: PilotTarget | None
    listener: Literal["up", "down", "external", "unknown", "xray"]
    backend: Literal["up", "down", "unknown"]


class EntryInbound(BaseModel):
    tag: str
    port: Port
    listen_address: str
    legacy_cascade: bool


class ExitInbound(BaseModel):
    tag: str
    port: Port
    cascade: bool


class ExitNode(BaseModel):
    haproxy_compatible: bool = True
    id: int
    name: str
    address: str
    inbounds: list[ExitInbound]


class RouteView(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    entry_node_id: int
    entry_inbound_tag: str
    mode: Mode
    listen_address: str
    listen_port: Port
    exit_node_id: int
    exit_inbound_tag: str
    enabled: bool
    revision: Revision
    status: Status
    detail: str | None
    operation_id: str | None
    pending_command: RouteCommand | None
    previous: RouteSettings | None
    host_count: int


class RouteInventory(BaseModel):
    supported: bool
    detail: str | None
    inbounds: list[EntryInbound]
    exits: list[ExitNode]
    routes: list[RouteView]
