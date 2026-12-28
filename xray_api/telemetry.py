"""Bounded QueryStats labels. Never expose email, route names or credentials."""

import logging
from contextvars import ContextVar
from time import monotonic

import grpc
from prometheus_client import Counter, Gauge, Histogram

logger = logging.getLogger("uvicorn.error")
stats_node = ContextVar("stats_node", default="other")
labels = ("node_id", "kind")
size = Gauge("xray_query_stats_response_bytes", "Last successful QueryStats protobuf size", labels)
duration = Histogram("xray_query_stats_duration_seconds", "QueryStats RPC time including errors", labels)
oversize = Counter("xray_query_stats_oversize", "QueryStats responses exceeding the receive limit", labels)
kinds = {"user>>>": "user", "outbound>>>": "outbound", "inbound>>>": "inbound"}


def observe(client, pattern, reset, started, response=None, error=None):
    # A reset may already have taken place. Monitoring must not prevent accounting.
    try:
        now = monotonic()
        node = stats_node.get()
        kind = kinds.get(pattern, "other")
        duration.labels(node, kind).observe(now - started)
        limit = client.receive_limit
        if error is not None:
            if error.code() == grpc.StatusCode.RESOURCE_EXHAUSTED and "larger than max" in (error.details() or ""):
                oversize.labels(node, kind).inc()
                logger.error(
                    "QueryStats response exceeds receive limit node=%s kind=%s limit_bytes=%d reset=%s",
                    node,
                    kind,
                    limit,
                    reset,
                )
            return
        count = response.ByteSize()
        size.labels(node, kind).set(count)
        if count * 4 >= limit * 3 and now >= client.next_size_warning.get(kind, 0):
            client.next_size_warning[kind] = now + 600
            logger.warning(
                "QueryStats near receive limit node=%s kind=%s bytes=%d limit_bytes=%d",
                node,
                kind,
                count,
                limit,
            )
    except Exception:
        logger.exception("Could not record QueryStats metrics")
