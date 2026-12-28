"""Update personal VLESS routes over the already authenticated Xray channel."""

from __future__ import annotations

import json
import subprocess
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from app import logger
from app.services.torrent_scope import exit_revision
from app.xray.cascade_config import PERSONAL_PREFIX as PREFIX
from app.xray.cascade_config import _personal_rules
from app.xray.torrent_wire import SnapshotWire
from xray_api.proto.app.router.command.command_pb2 import AddRuleRequest, RemoveRuleRequest

BALANCER = "CASCADE_BAL_" + PREFIX
RECONCILE_SUFFIX = "reconcile"
ROUTING_REQUEST_LIMIT = 4 * 1024 * 1024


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
        if _personal_rule(rule):
            continue
        if not _cascade_deny(rule):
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


def _personal_rule(rule):
    return (rule.get("outboundTag") or "").startswith(PREFIX) or (rule.get("balancerTag") or "").startswith(BALANCER)


def _cascade_deny(rule):
    return (
        rule.get("outboundTag") == "CASCADE_DENY"
        and rule.get("type") == "field"
        and set(rule) == {"type", "inboundTag", "outboundTag"}
        and len(rule["inboundTag"]) == 1
    )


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
    return compiled.outbound, router


@dataclass(frozen=True)
class RoutingUpdate:
    requests: tuple[AddRuleRequest, ...]
    temporary_tags: tuple[str, ...] = ()

    def apply(self, router) -> None:
        for request in self.requests:
            router.AddRule(request, timeout=30)
        for tag in self.temporary_tags:
            router.RemoveRule(RemoveRuleRequest(ruleTag=tag), timeout=10)


def prepare_routing_update(core, routing, compiled) -> RoutingUpdate:
    """Split a replacement while preserving the original rule order and default deny."""
    full = AddRuleRequest(config=compiled, shouldAppend=False)
    if full.ByteSize() <= ROUTING_REQUEST_LIMIT:
        return RoutingUpdate((full,))

    rules = routing["rules"]
    balancers = routing.get("balancers", [])
    entries = sorted({rule["inboundTag"][0] for rule in rules if _cascade_deny(rule)})
    if not entries or "API_INBOUND" in entries or routing.get("script"):
        raise ValueError("Large routing configuration cannot be staged with a cascade deny rule")

    common = {key: value for key, value in routing.items() if key not in ("rules", "balancers")}

    def compile_request(fragment, *, append):
        _, message = compile_config(core, {"routing": {**common, **fragment}})
        return AddRuleRequest(config=message, shouldAppend=append)

    def append_batches(field, items):
        if not items:
            return
        message = compile_request({field: items}, append=True)
        if message.ByteSize() <= ROUTING_REQUEST_LIMIT:
            yield message
        elif len(items) == 1:
            raise ValueError(f"Single routing item in {field} exceeds the Xray gRPC request limit")
        else:
            middle = len(items) // 2
            yield from append_batches(field, items[:middle])
            yield from append_batches(field, items[middle:])

    temporary_prefix = "npvpn-cascade-staging-"
    while any((rule.get("ruleTag") or "").startswith(temporary_prefix) for rule in rules):
        temporary_prefix = "_" + temporary_prefix
    deny_tag = temporary_prefix + "deny"
    deny = {"type": "field", "inboundTag": entries, "outboundTag": "CASCADE_DENY", "ruleTag": deny_tag}

    # Keep a prefix of the final rules live during installation. A connection
    # outside that prefix on any cascade entry hits the guard until the suffix
    # is complete. Unrelated traffic sees all of its original rules throughout.
    prefix_size = len(rules) * ROUTING_REQUEST_LIMIT * 3 // (full.ByteSize() * 4)
    while True:
        prefix, suffix = rules[:prefix_size], rules[prefix_size:]
        prefix_balancers = {rule.get("balancerTag") for rule in prefix}
        initial_balancers, late_balancers = [], []
        for balancer in balancers:
            tag = balancer["tag"]
            if not tag.startswith(BALANCER) or tag in prefix_balancers:
                initial_balancers.append(balancer)
            else:
                late_balancers.append(balancer)
        temporary = [
            {**rule, "ruleTag": f"{temporary_prefix}{index}"}
            for index, rule in enumerate(suffix)
            if not _personal_rule(rule) and not _cascade_deny(rule)
        ]
        first = compile_request({"rules": [*prefix, deny, *temporary], "balancers": initial_balancers}, append=False)
        if first.ByteSize() <= ROUTING_REQUEST_LIMIT:
            break
        if not prefix_size:
            raise ValueError("Cascade deny and unchanged routing rules exceed the Xray gRPC request limit")
        prefix_size //= 2

    requests = (first, *append_batches("balancers", late_balancers), *append_batches("rules", suffix))
    # Reverse removal keeps the remaining temporary rules a prefix of the
    # non-cascade suffix, preserving first-match precedence.
    temporary_tags = (*(rule["ruleTag"] for rule in reversed(temporary)), deny_tag)
    return RoutingUpdate(requests, temporary_tags)


def apply_delta(api, core, state, options, *, exit_only=False, before_replace=None):
    import grpc

    from xray_api import exceptions
    from xray_api.proto.app.proxyman.command import command_pb2 as handlers
    from xray_api.proto.app.proxyman.command.command_pb2_grpc import HandlerServiceStub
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
        update_routing = prepare_routing_update(core, cfg["routing"], rules)
        restore_routing = prepare_routing_update(core, state["routing"], rollback)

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
            replacing_rules = True
            update_routing.apply(router)
    except Exception:
        routing_restored = not replacing_rules
        if replacing_rules:
            try:
                restore_routing.apply(router)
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
        wire = SnapshotWire(node, session, expected)
        state = wire.state
        snapshot_revision = expected
        commit_snapshot = wire.commit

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
