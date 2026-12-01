"""One sudo-authorized, durable handoff between the Xray and HAProxy listener owners."""

from contextlib import ExitStack, contextmanager
from uuid import UUID, uuid5

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import func, select, text
from sqlalchemy.orm import sessionmaker

from app import xray
from app.db.models import ManagedRoute, ManagedRouteOperation, Node, ProxyHost
from app.models.haproxy_pilot import PilotResult
from app.models.managed_routes import RouteCommand, RouteInventory, RouteSettings, RouteState, RouteView
from app.services.haproxy_pilot import Peer, PilotService, conflict
from app.services.route_catalog import catalog, overlaps_catalog_listener
from app.utils.usage_runtime import UsageBusyError, usage_state
from app.xray.node import NodeAPIError
from app.xray.node_operations import NodeBusyError
from config import XRAY_NODE_REST_RESTART_TIMEOUT


class Rejected(Exception):
    """The node returned a definite rejection. It is safe to begin compensation."""


class Unconfirmed(Exception):
    """A peer may already have executed this request. Retry its durable intent."""


def settings(route):
    return RouteSettings.model_validate(route, from_attributes=True)


def is_haproxy(spec):
    return spec.enabled and spec.mode == "haproxy"


def is_cascade(spec):
    return spec.enabled and spec.mode == "xray"


class ManagedRoutes:
    def __init__(self, sessions: sessionmaker, node_id: int):
        self.sessions = sessions
        self.node_id = node_id

    def _peer(self, node_id: int) -> Peer:
        peer = PilotService(self.sessions, node_id)._peer()
        if peer is None:
            raise conflict("Для этой операции требуется активная REST-нода")
        return peer

    def _entry(self):
        peer = self._peer(self.node_id)
        info = peer.request("/")
        if not self._supports_v2(info):
            raise conflict("Нода не поддерживает управление отдельными маршрутами")
        allowed = info.get("effective_inbound_tags")
        if allowed is not None and (not isinstance(allowed, list) or not all(isinstance(tag, str) for tag in allowed)):
            raise NodeAPIError(0, "Некорректный список входов действующей ноды")
        return peer, set(allowed) if allowed is not None else None

    @staticmethod
    def _supports_v2(info):
        caps = info.get("capabilities") if isinstance(info, dict) else None
        return isinstance(caps, dict) and type(caps.get("managed_routes")) is int and caps["managed_routes"] == 2

    def _attest(self, peer, destination, *, cascade=False):
        if not self._supports_v2(peer.request("/")):
            if cascade:
                raise Rejected("Подтверждение каскада требует REST API v2 на выходной ноде")
            return
        params = dict(address=destination["address"], port=destination["port"], inbound_tag=destination["inbound_tag"])
        if cascade:
            with self.sessions() as db:
                node = db.get(Node, destination["exit_node_id"])
                params["client_id"] = (node.cascade_params or {}).get("uuid")
        result = peer.request("/managed-routes/xray-listener", **params)
        if not isinstance(result, dict) or result.get("listening") is not True:
            raise Rejected("Выходная нода не подтвердила инбаунд Xray и параметры каскада")

    def _state(self, peer, route):
        payload = peer.request(
            "/managed-routes/status",
            route_id=route.id,
            listen_address=route.listen_address,
            listen_port=route.listen_port,
        )
        state = RouteState.model_validate(payload)
        if state.route_id != route.id:
            raise Unconfirmed("Нода ответила на запрос другого маршрута")
        return state

    def status(self):
        try:
            (peer, allowed), detail = self._entry(), None
        except (HTTPException, NodeAPIError) as exc:
            if isinstance(exc, HTTPException) and exc.status_code == 404:
                raise
            peer, allowed, detail = None, None, str(exc.detail)
        with self.sessions() as db:
            entry = db.get(Node, self.node_id)
            if entry is None:
                raise HTTPException(404, "Нода не найдена")
            inbounds, exits = catalog(db, entry)
            if allowed is not None:
                inbounds = [inbound for inbound in inbounds if inbound.tag in allowed]
            rows = db.scalars(
                select(ManagedRoute).where(ManagedRoute.entry_node_id == self.node_id).order_by(ManagedRoute.id)
            ).all()
            counts = dict(
                db.execute(
                    select(ProxyHost.managed_route_id, func.count())
                    .where(ProxyHost.managed_route_id.in_([r.id for r in rows]))
                    .group_by(ProxyHost.managed_route_id)
                ).all()
            )
            views = []
            for row in rows:
                op = db.get(ManagedRouteOperation, row.pending_operation_id) if row.pending_operation_id else None
                data = {field: getattr(row, field) for field in RouteSettings.model_fields}
                views.append(
                    (
                        row,
                        RouteView(
                            **data,
                            id=row.id,
                            entry_node_id=row.entry_node_id,
                            listen_address=row.listen_address,
                            listen_port=row.listen_port,
                            revision=row.revision,
                            status="unknown",
                            detail=row.detail,
                            operation_id=row.pending_operation_id or row.operation_id,
                            previous=row.previous,
                            host_count=counts.get(row.id, 0),
                            pending_command=op.command if op else None,
                        ),
                    )
                )
        for row, view in views:
            if view.pending_command:
                view.status = "pending"
            elif row.detail:
                view.status = "error"
            elif peer:
                try:
                    state = self._state(peer, row)
                    self._check_observation(row, state)
                    if row.enabled and row.mode == "xray":
                        self._attest(
                            peer,
                            dict(address=row.listen_address, port=row.listen_port, inbound_tag=row.entry_inbound_tag),
                        )
                        self._attest(self._peer(row.exit_node_id), row.destination, cascade=True)
                    view.status = "active" if row.enabled else "disabled"
                except (HTTPException, NodeAPIError, ValidationError, Rejected, Unconfirmed) as exc:
                    view.detail = str(exc)[:1024]
        return RouteInventory(
            supported=bool(peer), detail=detail, inbounds=inbounds, exits=exits, routes=[view for _, view in views]
        )

    @staticmethod
    def _check_observation(row, state, *, initial=False):
        if state.revision != row.node_revision or state.enabled != is_haproxy(row):
            raise Rejected("Ревизия или владелец маршрута расходится с подтверждённым состоянием")
        if is_haproxy(row):
            destination = state.destination.model_dump() if state.destination else None
            if (state.listen_address, state.listen_port, destination) != (
                row.listen_address,
                row.listen_port,
                row.destination,
            ) or state.listener != "up":
                raise Rejected("Нода не подтверждает прежний слушатель HAProxy и его назначение")
            if not initial and state.backend != "up":
                raise Unconfirmed("HAProxy не подтверждает доступность выхода")
        elif row.revision and not row.enabled and state.listener != "down":
            raise Rejected("Порт отключённого маршрута занят")
        elif state.listener not in ("down", "xray") or (row.enabled and not initial and state.listener != "xray"):
            raise Rejected("Владение входным портом не подтверждено")

    @contextmanager
    def _guard(self, ids):
        from app.xray.operations import get_node_scheduler

        scheduler = get_node_scheduler()
        with ExitStack() as stack:
            # One web process normally owns node sessions. MySQL advisory locks also
            # exclude an old web worker completing an HTTP request during a rollout.
            with self.sessions() as db:
                engine = db.get_bind()
            connection = stack.enter_context(engine.connect()) if engine.dialect.name == "mysql" else None
            for node_id in sorted(set(ids)):
                if connection is not None:
                    name = f"panel-managed-route-{node_id}"
                    if connection.scalar(text("SELECT GET_LOCK(:name, 0)"), {"name": name}) != 1:
                        raise conflict("Нода занята применением маршрута")
                    stack.callback(connection.execute, text("SELECT RELEASE_LOCK(:name)"), {"name": name})
                stack.enter_context(usage_state.mutation(node_id))
                stack.enter_context(scheduler.mutation(node_id))
            yield

    def _reserve(self, command, operator, peer):
        key = str(command.operation_id)
        with self.sessions.begin() as db:
            nodes = {
                node_id: db.get(Node, node_id, with_for_update=True)
                for node_id in sorted({self.node_id, command.exit_node_id})
            }
            entry = nodes[self.node_id]
            if (
                entry is None
                or entry.deletion_pending
                or entry.control_session_id != peer.session_id
                or entry.config_apply_pending
            ):
                raise conflict("Регистрация ноды изменилась")
            row = db.scalar(
                select(ManagedRoute)
                .where(
                    ManagedRoute.entry_node_id == self.node_id,
                    ManagedRoute.entry_inbound_tag == command.entry_inbound_tag,
                )
                .with_for_update()
            )
            existing = db.get(ManagedRouteOperation, key)
            if existing:
                if not row or existing.route_id != row.id or existing.command != command.model_dump(mode="json"):
                    raise conflict("UUID операции уже использован для других параметров")
                if existing.stage not in ("done", "rejected") and existing.endpoint != peer.endpoint:
                    raise conflict("Для завершения операции нужен исходный адрес и сертификат")
                return existing.stage
            if (row and row.pending_operation_id) or (row.revision if row else 0) != command.expected_revision:
                raise conflict("Маршрут изменился или ожидает подтверждения предыдущей операции")
            if not command.enabled:
                if (
                    not row
                    or not row.enabled
                    or any(getattr(row, k) != getattr(command, k) for k in ("mode", "exit_node_id", "exit_inbound_tag"))
                ):
                    raise conflict("Выключить можно текущее подтверждённое назначение")
                destination = row.destination
            else:
                exit_node = nodes[command.exit_node_id]
                if exit_node is None or exit_node.deletion_pending:
                    raise conflict("Выходная нода удаляется или уже удалена")
                inbounds, exits = catalog(db, entry)
                inbound = next((ib for ib in inbounds if ib.tag == command.entry_inbound_tag), None)
                target = next((node for node in exits if node.id == command.exit_node_id), None)
                out = (
                    next((ib for ib in target.inbounds if ib.tag == command.exit_inbound_tag), None) if target else None
                )
                if not inbound or inbound.legacy_cascade or not target or not out:
                    raise conflict(
                        "Требуются доступные клиентские TCP-инбаунды. Проверьте адрес, порт и назначение обычному каскаду"
                    )
                if overlaps_catalog_listener(entry, inbound):
                    raise conflict("Порт пересекается с другим инбаундом каталога")
                if is_haproxy(command) and not target.haproxy_compatible:
                    raise conflict("Для HAProxy тип учёта БС-трафика на входной и выходной нодах должен совпадать")
                if is_cascade(command) and not out.cascade:
                    raise conflict("Для каскада требуется совместимый вход VLESS/REALITY выходной ноды")
                if row and (row.listen_address, row.listen_port) != (inbound.listen_address, inbound.port):
                    raise conflict("Адрес слушателя изменился в каталоге")
                destination = dict(address=target.address, port=out.port, inbound_tag=out.tag, exit_node_id=target.id)
                if row is None:
                    row = ManagedRoute(
                        entry_node_id=self.node_id,
                        entry_inbound_tag=inbound.tag,
                        listen_address=inbound.listen_address,
                        listen_port=inbound.port,
                        mode=command.mode,
                        exit_node_id=target.id,
                        exit_inbound_tag=out.tag,
                        enabled=False,
                    )
                    db.add(row)
                    db.flush()
            assert row is not None
            row.pending_operation_id, row.detail = key, None
            db.add(
                ManagedRouteOperation(
                    id=key,
                    route_id=row.id,
                    command=command.model_dump(mode="json"),
                    endpoint=peer.endpoint,
                    operator=operator,
                    destination=destination,
                    node_revision=row.node_revision,
                    stage="preflight",
                )
            )
            return "preflight"

    def _load(self, key):
        with self.sessions() as db:
            op = db.get(ManagedRouteOperation, key)
            row = db.get(ManagedRoute, op.route_id)
            return op, row

    def _stage(self, key, stage, *, detail=None, prior_listener=None):
        with self.sessions.begin() as db:
            op = db.get(ManagedRouteOperation, key)
            op.stage = stage
            if prior_listener is not None:
                op.prior_listener = prior_listener
            if detail:
                op.detail = detail[:1024]
                db.get(ManagedRoute, op.route_id).detail = op.detail

    def _project(self, route_id, spec, *, unmanaged=False):
        with self.sessions.begin() as db:
            row = db.get(ManagedRoute, route_id)
            row.xray_excluded = not is_cascade(spec) and not unmanaged
            row.xray_exit_node_id = spec.exit_node_id if is_cascade(spec) else None
            row.xray_exit_tag = spec.exit_inbound_tag if is_cascade(spec) else None

    def _restart(self, node_id, peer, *, required=None):
        from app.xray.node_config import node_config_json
        from app.xray.operations import _blocked_user_ids, _cascade_kwargs

        with self.sessions() as db:
            node = db.get(Node, node_id)
            tags = [i.tag for i in node.inbounds]
            kwargs = _cascade_kwargs(db, node)
            blocked = _blocked_user_ids(db, node_id)
        if required and not any(
            r["entry_inbound_tag"] == required.entry_inbound_tag
            and r["exit_node_id"] == required.exit_node_id
            and r["cascade_inbound_tag"] == required.exit_inbound_tag
            for r in kwargs.get("entry_routes", [])
        ):
            raise Rejected("Не удалось собрать подтверждённое назначение каскада")
        payload = node_config_json(xray.config.include_db_users(), tags, kwargs, blocked)
        reply = peer.request("/restart", config=payload, _timeout=XRAY_NODE_REST_RESTART_TIMEOUT)
        if not isinstance(reply, dict) or reply.get("started") is not True:
            raise Rejected("Нода не подтвердила запуск Xray")
        peer.node.inbound_tags = set(tags)
        peer.node.excluded_inbound_tags = set(kwargs.get("excluded_tags", ()))

    def _wire(self, peer, row, op, label, revision, enabled, destination):
        key = str(uuid5(UUID(op.id), label))
        payload = peer.request(
            "/managed-routes/apply",
            route_id=row.id,
            operation_id=key,
            expected_revision=revision,
            listen_address=row.listen_address,
            listen_port=row.listen_port,
            enabled=enabled,
            destination=destination,
        )
        result = PilotResult.model_validate(payload)
        if str(result.operation_id) != key:
            raise Unconfirmed("Нода вернула результат другой операции")
        if result.outcome in ("rejected", "rollback_failed"):
            raise Rejected(result.detail)
        if result.outcome != "applied" or result.revision != revision + 1:
            raise Unconfirmed(result.detail)
        return result.revision

    def _finish(self, key, command, revision, *, rejected=False, failure=None, cleanup_exit=None):
        from app.services.managed_host_routes import sync_route_hosts

        with self.sessions.begin() as db:
            op = db.get(ManagedRouteOperation, key)
            row = db.get(ManagedRoute, op.route_id, with_for_update=True)
            # The old peer may be offline. Its normal config-apply recovery
            # persists across panel restarts and rebuilds from current projections.
            if cleanup_exit is not None:
                retired = db.get(Node, cleanup_exit, with_for_update=True)
                if retired is not None:
                    retired.config_apply_pending = True
            if not rejected:
                row.previous = settings(row).model_dump()
                for attr in RouteSettings.model_fields:
                    setattr(row, attr, getattr(command, attr))
                row.destination = op.destination
                row.revision += 1
                row.detail = None
            if failure:
                row.detail = op.detail = failure[:1024]
            elif rejected:
                row.detail = op.detail
            row.pending_operation_id = None
            row.operation_id, row.node_revision = key, revision
            op.stage = "rejected" if rejected else "done"
            changed = not rejected and sync_route_hosts(db, row)
            if changed:
                op.stage, row.pending_operation_id = "publish", key
        if changed:
            self._publish(key)

    def _publish(self, key):
        # The listener and host rows are already committed. A failed cache build
        # can leave a nonempty prefix which DictStorage would serve indefinitely.
        try:
            xray.hosts.update()
        except Exception as exc:
            xray.hosts.clear()
            raise Unconfirmed("Не удалось обновить кэш подписок") from exc
        with self.sessions.begin() as db:
            op = db.get(ManagedRouteOperation, key)
            row = db.get(ManagedRoute, op.route_id, with_for_update=True)
            row.pending_operation_id, row.detail, op.stage = None, None, "done"

    def _clean_exit(self, node_id):
        """Refresh an available retired exit; persist a retry for an unavailable one."""
        if node_id is None:
            return None
        try:
            self._restart(node_id, self._peer(node_id))
        except (HTTPException, NodeAPIError, Rejected, Unconfirmed):
            return node_id
        return None

    def _transition(self, command, peer, op, row):
        old = settings(row)
        before, after = is_haproxy(old), is_haproxy(command)
        revision = op.node_revision
        if before and not after:
            revision = self._wire(peer, row, op, "release", revision, False, row.destination)
        self._project(row.id, command)
        if is_cascade(command):
            try:
                target_peer = self._peer(command.exit_node_id)
                self._restart(command.exit_node_id, target_peer)
                self._attest(target_peer, op.destination, cascade=True)
            except (HTTPException, NodeAPIError, Unconfirmed) as exc:
                # The entry has not been restarted for the new cascade. If the
                # exit accepted a request whose reply was lost, cleanup will
                # reapply its current projection through the durable lifecycle.
                raise Rejected("Выход не подтвердил новую конфигурацию Xray") from exc
        if after:
            if not before and op.prior_listener == "xray" and self._state(peer, row).listener == "xray":
                self._restart(self.node_id, peer)
            revision = self._wire(peer, row, op, "activate", revision, True, op.destination)
        elif command.enabled or not before:
            self._restart(self.node_id, peer, required=command if is_cascade(command) else None)
        state = self._state(peer, row)
        if state.revision != revision or state.enabled != after:
            raise Unconfirmed("Нода не подтвердила требуемую ревизию")
        if after and (
            state.listener != "up"
            or not state.destination
            or state.destination.model_dump() != op.destination
            or state.backend != "up"
        ):
            raise Rejected("HAProxy не подтвердил слушатель или доступность назначения")
        if not command.enabled and state.listener != "down":
            raise Rejected("Входной порт не закрылся")
        if is_cascade(command):
            if state.listener != "xray":
                raise Rejected("Xray не занял входной порт")
            self._attest(
                peer, dict(address=row.listen_address, port=row.listen_port, inbound_tag=row.entry_inbound_tag)
            )
        retired = (
            old.exit_node_id
            if is_cascade(old) and (not is_cascade(command) or command.exit_node_id != old.exit_node_id)
            else None
        )
        self._finish(op.id, command, revision, cleanup_exit=self._clean_exit(retired))

    def _undo(self, command, peer, op, row):
        prior = settings(row)
        state = self._state(peer, row)
        if state.listener in ("external", "unknown") or state.revision not in range(
            op.node_revision, op.node_revision + 3
        ):
            raise Unconfirmed("Откат ожидает подтверждения владельца порта")
        revision = state.revision
        if state.enabled and (
            not is_haproxy(prior) or state.destination is None or state.destination.model_dump() != row.destination
        ):
            if (
                not is_haproxy(command)
                or not state.destination
                or state.destination.model_dump() != op.destination
                or state.revision != op.node_revision + 1
            ):
                raise Unconfirmed("Состояние HAProxy изменено другой операцией")
            if not is_haproxy(prior):
                revision = self._wire(peer, row, op, "undo-release", revision, False, op.destination)
        # Revision zero had no panel-owned route. Restore its original Xray
        # listener only if it owned the port before the first handoff.
        unmanaged = row.revision == 0 and not prior.enabled
        if op.prior_listener == "down" and state.listener == "xray":
            self._project(row.id, prior.model_copy(update={"enabled": False}))
            self._restart(self.node_id, peer)
        self._project(row.id, prior, unmanaged=unmanaged)
        retired = command.exit_node_id if is_cascade(command) else None
        if is_cascade(prior) and prior.exit_node_id == retired:
            try:
                target_peer = self._peer(prior.exit_node_id)
                self._restart(prior.exit_node_id, target_peer)
                self._attest(target_peer, row.destination, cascade=True)
                retired = None
            except (HTTPException, NodeAPIError, Rejected, Unconfirmed):
                # Restore ingress and leave the exit to durable config recovery.
                pass
        else:
            retired = self._clean_exit(retired)
        if is_haproxy(prior):
            if state.listener == "xray":
                self._restart(self.node_id, peer)
            if not state.enabled or state.destination is None or state.destination.model_dump() != row.destination:
                revision = self._wire(peer, row, op, "undo-activate", revision, True, row.destination)
        elif op.prior_listener == "xray":
            self._restart(self.node_id, peer, required=prior if is_cascade(prior) else None)
        observed = self._state(peer, row)
        if (
            observed.revision != revision
            or observed.listener != op.prior_listener
            or observed.enabled != is_haproxy(prior)
        ):
            raise Unconfirmed("Возврат прежнего слушателя не подтверждён")
        self._finish(op.id, command, revision, rejected=True, cleanup_exit=retired)

    def _execute(self, command, peer, key):
        op, row = self._load(key)
        if op.stage == "publish":
            self._publish(key)
            return
        if op.stage == "preflight":
            try:
                state = self._state(peer, row)
                self._check_observation(row, state, initial=True)
                if state.listener == "xray":
                    self._attest(
                        peer, dict(address=row.listen_address, port=row.listen_port, inbound_tag=row.entry_inbound_tag)
                    )
                if command.enabled:
                    # An ordinary HA exit may run an older or RPyC node. API v2
                    # exits attest the precise effective tag before listener handoff.
                    if is_cascade(command):
                        target = self._peer(command.exit_node_id)
                        if not self._supports_v2(target.request("/")):
                            raise Rejected("Для нового каскада нужен REST API v2 на выходной ноде")
                    else:
                        target = PilotService(self.sessions, command.exit_node_id)._peer()
                    if target:
                        self._attest(target, op.destination)
            except (Rejected, NodeAPIError, HTTPException, Unconfirmed) as exc:
                # Preflight precedes any side effects; even a timeout can close
                # this intent immediately and free the entry for a new selection.
                self._finish(key, command, row.node_revision, rejected=True, failure=str(exc))
                return
            self._stage(key, "apply", prior_listener=state.listener)
            op, row = self._load(key)
        if op.stage == "apply":
            try:
                self._transition(command, peer, op, row)
                return
            except (NodeAPIError, Rejected) as exc:
                if isinstance(exc, NodeAPIError) and exc.status_code not in (409, 422, 503):
                    raise
                self._stage(key, "undo", detail=str(exc))
                op, row = self._load(key)
        self._undo(command, peer, op, row)

    def apply(self, command: RouteCommand, operator: str):
        key = str(command.operation_id)
        with self.sessions() as db:
            prior_exit = db.scalar(
                select(ManagedRoute.exit_node_id).where(
                    ManagedRoute.entry_node_id == self.node_id,
                    ManagedRoute.entry_inbound_tag == command.entry_inbound_tag,
                    ManagedRoute.mode == "xray",
                    ManagedRoute.enabled.is_(True),
                )
            )
        ids = [self.node_id, command.exit_node_id]
        if prior_exit:
            ids.append(prior_exit)
        try:
            with self._guard(ids):
                peer, allowed = self._entry()
                if command.enabled and allowed is not None and command.entry_inbound_tag not in allowed:
                    raise conflict("Вход отключён локальной конфигурацией ноды")
                stage = self._reserve(command, operator, peer)
                if stage not in ("done", "rejected"):
                    try:
                        self._execute(command, peer, key)
                    except (HTTPException, NodeAPIError, Unconfirmed, Rejected, ValidationError) as exc:
                        with self.sessions.begin() as db:
                            op = db.get(ManagedRouteOperation, key)
                            db.get(ManagedRoute, op.route_id).detail = f"Ожидает сверки: {exc}"[:1024]
        except (NodeBusyError, UsageBusyError) as exc:
            raise conflict("Нода занята. Повторите операцию с тем же UUID") from exc
        except NodeAPIError as exc:
            raise HTTPException(503, "Действующая сессия ноды недоступна") from exc
        return self.status()
