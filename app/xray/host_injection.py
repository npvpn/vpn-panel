"""Чистые правила выбора хостов, без пользовательских ключей, БД и app runtime."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from functools import partial
from time import monotonic

from pydantic import ValidationError

from app.models.host_injection import (
    SELECTION_SECONDS,
    HostInjection,
    IdSelector,
    InjectionDiagnostic,
    InjectionGroup,
    InjectionGroupPreview,
    InjectionPreview,
    RegexSelector,
    compile_selector,
)


class InjectionError(ValueError):
    def __init__(self, code: str, host_id: int | None = None):
        self.code = code
        self.host_id = host_id
        super().__init__(code)


def template_injection(template: Mapping) -> HostInjection | None:
    keys = [key for key in ("npvpn", "remnawave") if key in template]
    if len(keys) > 1:
        raise InjectionError("conflicting_directives")
    if not keys:
        return None
    value = template[keys[0]]
    if not isinstance(value, dict) or "enabled" in value:
        raise InjectionError("invalid_directive")
    return HostInjection.model_validate(value)


def resolve_host_injection(host_override: dict | None, template: Mapping) -> HostInjection | None:
    # Validate both even when the form overrides a malformed document.
    inherited = template_injection(template)
    value = HostInjection.model_validate(host_override) if host_override is not None else inherited
    return value if value is not None and value.enabled else None


def uses_only_injected_hosts(host_override: dict | None, template: Mapping) -> bool:
    injection = resolve_host_injection(host_override, template)
    return injection is not None and not injection.addVirtualHostAsOutbound


def strip_injection_directives(template: dict) -> dict:
    result = deepcopy(template)
    result.pop("npvpn", None)
    result.pop("remnawave", None)
    return result


def select_injected_hosts(
    group: InjectionGroup, recipient: Mapping, hosts: Sequence[Mapping], *, deadline: float
) -> list[Mapping]:
    if monotonic() >= deadline:
        raise InjectionError("selector_timeout")
    candidates = [
        host
        for host in hosts
        if host.get("id") != recipient.get("id")
        and not host.get("is_disabled")
        and not host.get("is_placeholder")
        and (group.selectFrom == "ALL" or bool(host.get("is_hidden")) == (group.selectFrom == "HIDDEN"))
    ]
    if isinstance(group.selector, IdSelector):
        by_id = {host["id"]: host for host in candidates}
        return [by_id[id_] for id_ in group.selector.values if id_ in by_id]
    candidates.sort(key=lambda host: (host.get("order") or 0, host["id"]))
    if not isinstance(group.selector, RegexSelector):
        tag = recipient.get("group_tag")
        return [host for host in candidates if tag and host.get("group_tag") == tag]
    pattern = compile_selector(group.selector.pattern)
    key = "remark" if group.selector.type == "remarkRegex" else "group_tag"
    result = []
    for host in candidates:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise InjectionError("selector_timeout")
        value = host.get(key) or ""
        if len(value) > 512:
            raise InjectionError("selector_input_too_long")
        try:
            if pattern.search(value, timeout=remaining):
                result.append(host)
        except TimeoutError as exc:
            raise InjectionError("selector_timeout") from exc
    return result


@dataclass(frozen=True)
class InjectionCatalog:
    """Only hosts available to this audience, with one deadline for all groups."""

    hosts: Sequence[Mapping]
    injection_for: Callable[[Mapping], HostInjection | None]
    deadline: float
    denied_ids: Collection[int] = ()
    parents: dict[int, set[int]] | None = None

    def _children(self, host, groups, *, inspect_group):
        for group in groups:
            matches = select_injected_hosts(group, host, self.hosts, deadline=self.deadline)
            if inspect_group is not None:
                inspect_group(group, host, bool(matches))
            if self.parents is not None:
                for source in matches:
                    self.parents.setdefault(source["id"], set()).add(host["id"])
            yield from matches

    def expand(
        self,
        group: InjectionGroup,
        recipient: Mapping,
        *,
        report: Callable[[str, int], None],
        inspect_group: Callable[[InjectionGroup, Mapping, bool], None] | None = None,
    ) -> list[tuple[Mapping, bool]]:
        """One ordered pool per outer group. A permitted path wins over a denied one."""
        visited: dict[int, bool] = {}
        endpoints: dict[int, tuple[Mapping, bool]] = {}
        children = partial(self._children, inspect_group=inspect_group)

        # Iterators preserve selector order without recursing on user-defined graphs.
        stack = [(recipient.get("id"), False, children(recipient, [group]))]
        active = {recipient.get("id")}
        cycles = set()
        while stack:
            if monotonic() >= self.deadline:
                raise InjectionError("selector_timeout")
            parent, inherited_denial, sources = stack[-1]
            host = next(sources, None)
            if host is None:
                active.remove(parent)
                stack.pop()
                continue
            host_id = host["id"]
            if host_id in active:
                if host_id not in cycles:
                    report("injection_cycle", host_id)
                    cycles.add(host_id)
                continue
            denied = inherited_denial or host_id in self.denied_ids
            # Revisit a restricted subtree at most once if another path grants access.
            if host_id in visited and (denied or not visited[host_id]):
                continue
            visited[host_id] = denied
            try:
                injection = self.injection_for(host)
            except ValueError:
                report("invalid_source", host_id)
                continue
            if injection is None or injection.addVirtualHostAsOutbound:
                endpoints[host_id] = (host, denied)
            if injection is not None and injection.injectHosts:
                active.add(host_id)
                stack.append((host_id, denied, children(host, injection.injectHosts)))
        return list(endpoints.values())


def validate_composed_tag_graph(config: dict) -> None:
    """Проверка ссылок после managed rewrite, до выдачи готового документа."""
    outbounds = config.get("outbounds", [])
    tags = {item["tag"] for item in outbounds if item.get("tag")}
    routing = config.get("routing") or {}
    balancers = routing.get("balancers", [])
    balancer_tags = [item.get("tag") for item in balancers]
    if len(balancer_tags) != len(set(balancer_tags)):
        raise InjectionError("duplicate_balancer_tag")

    def require_tag(tag):
        if tag and tag not in tags:
            raise InjectionError("unresolved_outbound_tag")

    for rule in routing.get("rules", []):
        require_tag(rule.get("outboundTag"))
        if rule.get("balancerTag") and rule["balancerTag"] not in balancer_tags:
            raise InjectionError("unresolved_balancer_tag")
    for balancer in balancers:
        require_tag(balancer.get("fallbackTag"))
        if not any(tag.startswith(prefix) for prefix in balancer.get("selector", []) for tag in tags):
            raise InjectionError("empty_balancer_selector")
    for outbound in outbounds:
        require_tag((outbound.get("proxySettings") or {}).get("tag"))
        stream = outbound.get("streamSettings") or {}
        require_tag((stream.get("sockopt") or {}).get("dialerProxy"))


def _source_issue(group, parent, host_id, host, active_inbounds):
    if host_id == parent.get("id"):
        return "self_source"
    if host is None:
        return "missing_source"
    if host.get("is_placeholder"):
        return "placeholder_source"
    if host.get("is_disabled"):
        return "disabled_source"
    if host.get("inbound_tag") not in active_inbounds:
        return "inactive_inbound"
    if group.selectFrom != "ALL" and bool(host.get("is_hidden")) != (group.selectFrom == "HIDDEN"):
        return "visibility_mismatch"
    return None


def diagnose_injection(
    recipient: Mapping, hosts: Sequence[Mapping], template_for: Callable, active_inbounds: set[str]
) -> InjectionPreview:
    """Read-only source selection preview, not a per-user endpoint/render check."""
    result = InjectionPreview()

    def issue(code, host_id=None, *, group=None, path="", level="warning"):
        result.issues.append(InjectionDiagnostic(code=code, group=group, host_id=host_id, path=path, level=level))

    try:
        injection = resolve_host_injection(
            recipient.get("host_injection"), template_for(recipient.get("client_config_id"))
        )
    except ValidationError as exc:
        for error in exc.errors(include_input=False, include_url=False):
            issue("invalid_directive", level="error", path=".".join(map(str, error["loc"])))
        return result
    except ValueError as exc:
        issue(exc.code if isinstance(exc, InjectionError) else "invalid_template", level="error")
        return result
    if injection is None:
        return result
    result.active = True
    if recipient.get("is_disabled"):
        issue("recipient_disabled")
    if recipient.get("is_hidden"):
        issue("recipient_hidden")
    by_id = {host.get("id"): host for host in hosts}
    eligible = [host for host in hosts if host.get("inbound_tag") in active_inbounds]

    def inspect_group(group, parent, matched, *, index):
        path = "" if parent is recipient else f"{parent.get('remark') or ''} #{parent['id']}".strip()
        if parent is not recipient and not matched:
            issue("empty_group", group=index, path=path)
        if group.selector.type == "sameTagAsRecipient" and not parent.get("group_tag"):
            issue("recipient_tag_missing", group=index, path=path)
        if isinstance(group.selector, IdSelector):
            for id_ in group.selector.values:
                reason = _source_issue(group, parent, id_, by_id.get(id_), active_inbounds)
                if reason:
                    issue(reason, group=index, host_id=id_, path=path)

    prefixes = set()
    catalog = InjectionCatalog(
        eligible,
        injection_for=lambda host: resolve_host_injection(
            host.get("host_injection"), template_for(host.get("client_config_id"))
        ),
        deadline=monotonic() + SELECTION_SECONDS,
    )
    for index, group in enumerate(injection.injectHosts, 1):
        preview = InjectionGroupPreview(group=index, pattern=getattr(group.selector, "pattern", ""))
        result.groups.append(preview)
        if group.tagPrefix is not None:
            if group.tagPrefix in prefixes:
                issue("duplicate_group_prefix", group=index, level="error")
            prefixes.add(group.tagPrefix)
        try:
            sources = catalog.expand(
                group,
                recipient,
                report=partial(issue, group=index),
                inspect_group=partial(inspect_group, index=index),
            )
            preview.host_ids.extend(host["id"] for host, _ in sources)
        except InjectionError as exc:
            issue(exc.code, group=index, level="error")
            break
        if not preview.host_ids:
            issue("empty_group", group=index)
    if not injection.addVirtualHostAsOutbound and not any(group.host_ids for group in result.groups):
        issue("empty_injection", level="error")
    return result
