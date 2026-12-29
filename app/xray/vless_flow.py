def supports_xtls_flow(inbound: dict) -> bool:
    """Use the same transport rules for startup clients and live user updates."""
    return (
        inbound.get("network", "tcp") in ("tcp", "raw", "kcp")
        and inbound.get("tls") in ("tls", "reality")
        and inbound.get("header_type") != "http"
    )
