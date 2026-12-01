"""A managed route reserves its physical TCP endpoint as well as its catalog tag."""

from ipaddress import IPv4Address, IPv6Address, ip_address


def _address(value):
    if isinstance(value, dict):
        value = value.get("address")
    if not value:
        return IPv4Address(0)
    try:
        address = ip_address(value)
    except ValueError:
        # A domain or an environment substitution may resolve to any interface.
        return None
    if isinstance(address, IPv6Address) and address.ipv4_mapped:
        return address.ipv4_mapped
    return address


def _shares_address(listen, reserved):
    if isinstance(listen, str) and listen.startswith(("/", "@")):
        return False
    candidate, owner = _address(listen), _address(reserved)
    if candidate is None or owner is None:
        return True
    if isinstance(candidate, IPv6Address):
        return candidate.is_unspecified
    return candidate == owner or candidate.is_unspecified or owner.is_unspecified


def _covers_port(value, reserved):
    if value is None:
        return False
    if isinstance(value, list):
        return any(_covers_port(item, reserved) for item in value)
    for interval in str(value).split(","):
        lo, _, hi = interval.strip().partition("-")
        try:
            if int(lo) <= reserved <= int(hi or lo):
                return True
        except ValueError:
            # Unknown/env-resolved port specifications cannot prove disjointness.
            return True
    return False


def binding_conflicts(inbounds, bindings):
    """Return missing/moved owner tags and all effective aliases overlapping their endpoint."""
    blocked = set()
    for tag, address, port in bindings:
        found = False
        for inbound in inbounds:
            raw_tag, listen, ports = inbound["tag"], inbound.get("listen"), inbound.get("port")
            if raw_tag == tag:
                if found or _address(listen) != _address(address) or str(ports) != str(port):
                    blocked.add(tag)
                found = True
            elif _covers_port(ports, port) and _shares_address(listen, address):
                blocked.add(raw_tag)
        if not found:
            blocked.add(tag)
    return blocked
