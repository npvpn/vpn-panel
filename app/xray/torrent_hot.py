"""Update personal VLESS routes over the already authenticated Xray channel."""

import json
import subprocess
from collections import defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory

from app import logger
from app.services.torrent_scope import exit_revision
from app.xray.cascade_config import PERSONAL_PREFIX as PREFIX
from app.xray.cascade_config import _personal_rules

BALANCER = "CASCADE_BAL_" + PREFIX
RECONCILE_SUFFIX = "reconcile"


def needs_reconcile(revision: str | None) -> bool:
    return bool(revision and revision.partition(".")[2] == RECONCILE_SUFFIX)


def plan(state, options, *, exit_only=False):
    if any(not email.startswith("cascade-") for _, email in state.get("clients", [])):
        raise ValueError("Non-service account in hot snapshot")
    if any(not tag.startswith(PREFIX) for tag in state.get("outbounds", [])):
        raise ValueError("Non-personal outbound in hot snapshot")
    clients = {(c["inbound_tag"], c["email"]): c["uuid"] for c in options.get("cascade_clients", []) if c.get("email")}
    if any(tag not in state["flows"] for tag, _ in clients):
        raise ValueError("Missing VLESS inbound")
    if exit_only:
        return {"outbounds": [{"tag": tag} for tag in state["outbounds"]], "routing": state["routing"]}, clients
    groups = defaultdict(list)
    for route in options.get("entry_routes", ()):
        groups[route["entry_inbound_tag"]].append(route)
    accounts = options.get("personal", {})
    original = state["routing"]
    routing = {
        **original,
        "rules": [],
        "balancers": [b for b in original.get("balancers", []) if not b["tag"].startswith(BALANCER)],
    }
    cfg = {"outbounds": [], "routing": routing}
    seen = set()
    for rule in original["rules"]:
        if rule.get("outboundTag", "").startswith(PREFIX) or rule.get("balancerTag", "").startswith(BALANCER):
            continue
        if rule.get("outboundTag") != "CASCADE_DENY":
            routing["rules"].append(rule)
            continue
        (tag,) = rule["inboundTag"]
        if tag not in accounts or not groups[tag] or tag in seen:
            raise ValueError("Missing or ambiguous personal route")
        seen.add(tag)
        routing["rules"].extend(_personal_rules(cfg, tag, groups[tag], accounts[tag], options["strategy"]))
    if seen != set(accounts):
        raise ValueError("Personal route not initialized")
    return cfg, clients


def compile_config(core, config):
    from xray_api.proto.core.config_pb2 import Config

    with TemporaryDirectory() as root:
        path = Path(root, "delta.json")
        binary = path.with_suffix(".pb")
        path.write_text(json.dumps(config))
        subprocess.run(
            [core, "convert", "pb", "-o", str(binary), str(path)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
        )
        compiled = Config.FromString(binary.read_bytes())
    (router,) = [app for app in compiled.app if app.type == "xray.app.router.Config"]
    if router.ByteSize() >= 4 * 1024 * 1024 - 1024:
        raise ValueError("Routing update exceeds default gRPC message limit")
    return compiled.outbound, router


def apply_delta(api, core, state, options, *, exit_only=False, before_replace=None):
    import grpc

    from xray_api import exceptions
    from xray_api.proto.app.proxyman.command import command_pb2 as handlers
    from xray_api.proto.app.proxyman.command.command_pb2_grpc import HandlerServiceStub
    from xray_api.proto.app.router.command.command_pb2 import AddRuleRequest
    from xray_api.proto.app.router.command.command_pb2_grpc import RoutingServiceStub
    from xray_api.types.account import VLESSAccount

    cfg, clients = plan(state, options, exit_only=exit_only)
    old_clients = set(map(tuple, state["clients"]))
    old_tags = set(state["outbounds"])
    tags = {ob["tag"] for ob in cfg["outbounds"]}
    changed = cfg["routing"] != state["routing"] and bool(tags or old_tags)
    handler = HandlerServiceStub(api._channel)
    router = RoutingServiceStub(api._channel)
    if changed:
        additions = [ob for ob in cfg["outbounds"] if ob["tag"] not in old_tags]
        outgoing, rules = compile_config(core, dict(outbounds=additions, routing=cfg["routing"]))
        _, rollback = compile_config(core, dict(routing=state["routing"]))
        if {ob.tag for ob in outgoing} != tags - old_tags:
            raise ValueError("Incomplete outbound compilation")

    def remove_client(tag, email):
        try:
            api.remove_inbound_user(tag=tag, email=email, timeout=10)
        except exceptions.EmailNotFoundError:
            pass

    def remove_outbound(tag):
        handler.RemoveOutbound(handlers.RemoveOutboundRequest(tag=tag), timeout=10)

    added_clients = []
    added_outbounds = []
    replacing_rules = False
    # Even client-only changes can diverge from the last acknowledged snapshot.
    clients_changed = clients.keys() != old_clients
    restore_snapshot = before_replace() if clients_changed and before_replace is not None else None
    uncertain_client = False
    try:
        for tag, email in clients.keys() - old_clients:
            account = VLESSAccount(email=email, id=clients[tag, email], flow=state["flows"][tag])
            try:
                api.add_inbound_user(tag=tag, user=account, timeout=10)
            except exceptions.EmailExistsError:
                # A pre-existing client is not part of the old snapshot. Keep the marker on rollback.
                uncertain_client = True
                continue
            except Exception:
                uncertain_client = True
                raise
            added_clients.append((tag, email))
        if changed:
            for ob in outgoing:
                try:
                    handler.AddOutbound(handlers.AddOutboundRequest(outbound=ob), timeout=10)
                except grpc.RpcError as error:
                    if "existing tag found: " + ob.tag not in (error.details() or ""):
                        raise
                    continue
                added_outbounds.append(ob.tag)
            if not clients_changed and before_replace is not None:
                restore_snapshot = before_replace()
            # Xray replaces the complete rule list, including the node's API rule.
            replacing_rules = True
            router.AddRule(AddRuleRequest(config=rules, shouldAppend=False), timeout=30)
    except Exception:
        routing_restored = not replacing_rules
        if replacing_rules:
            try:
                router.AddRule(AddRuleRequest(config=rollback, shouldAppend=False), timeout=30)
            except Exception:
                logger.exception("Could not restore pre-update cascade routing")
            else:
                routing_restored = True
        if not routing_restored:
            # The replacement rules may already be using the new resources.
            raise
        # Only a successful add proves ownership. Reconcile ambiguous RPCs on the next sync.
        cleanup_confirmed = not uncertain_client
        for tag in reversed(added_outbounds):
            try:
                remove_outbound(tag)
            except Exception:
                cleanup_confirmed = False
                logger.exception("Could not roll back cascade outbound tag=%s", tag)
        for tag, email in reversed(added_clients):
            try:
                remove_client(tag, email)
            except Exception:
                cleanup_confirmed = False
                logger.exception("Could not roll back cascade client inbound=%s email=%s", tag, email)
        if cleanup_confirmed and restore_snapshot is not None:
            try:
                restore_snapshot()
            except Exception:
                logger.exception("Could not confirm restored cascade snapshot")
        raise
    for tag in old_tags - tags:
        remove_outbound(tag)
    for tag, email in old_clients - clients.keys():
        remove_client(tag, email)
    return dict(
        instance=state["instance"],
        routing=cfg["routing"] if changed else state["routing"],
        outbounds=sorted(tags),
        clients=sorted(clients),
    )


def sync(sessions, node_id, node, session, expected, revision):
    from app import xray
    from app.db.models import Node
    from app.xray.operations import _cascade_kwargs, _node_operation_lock

    with _node_operation_lock(node_id):
        if xray.nodes.get(node_id) is not node or node._session_id != session:
            raise RuntimeError("Node session changed")
        if needs_reconcile(expected):
            raise RuntimeError("Unconfirmed cascade routing requires reconciliation")
        with sessions() as db:
            options = _cascade_kwargs(db, db.get(Node, node_id))
            if options.get("torrent_revision") != revision:
                raise RuntimeError("Desired configuration changed")
        state = node.pilot_request(session, "/torrent-sync", expected=expected)
        snapshot_revision = expected

        def commit_snapshot(current, target, snapshot):
            result = node.pilot_request(session, "/torrent-sync", expected=current, revision=target, state=snapshot)
            if result.get("revision") != target:
                raise RuntimeError("Unconfirmed hot configuration")

        def mark_pending():
            nonlocal snapshot_revision
            pending = f"{expected.partition('.')[0]}.{RECONCILE_SUFFIX}"
            # Leave a process-bound marker before clients or rules can diverge from the snapshot.
            snapshot_revision = pending
            commit_snapshot(expected, pending, state)

            def restore_snapshot():
                nonlocal snapshot_revision
                commit_snapshot(pending, expected, state)
                snapshot_revision = expected

            return restore_snapshot

        try:
            updated = apply_delta(
                node.api,
                xray.core.executable_path,
                state,
                options,
                exit_only=revision == exit_revision(revision),
                before_replace=mark_pending,
            )
            commit_snapshot(snapshot_revision, revision, updated)
        except Exception:
            if snapshot_revision != expected:
                node.torrent_revision = None
            raise
