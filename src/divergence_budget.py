"""One cumulative, cancellation-aware budget across all graph attempts."""

import sys
import time

import anyio

from config import (
    DIVERGENCE_MAX_TRANSITIONS,
    DIVERGENCE_MAX_WAVE_CACHE_BYTES,
    DIVERGENCE_MAX_RESTARTS,
)
from .cancellation import check_cancelled


class BudgetExceeded(Exception):
    def __init__(self, limit):
        self.limit = limit
        super().__init__(limit)


class TraceRestart(Exception):
    def __init__(self, side, reason):
        self.side, self.reason = side, reason
        super().__init__(reason)


class Budget:
    def __init__(self, limits):
        self.limits = limits
        self.started = time.monotonic()
        self.deadline = self.started + limits["timeout_sec"]
        self.nodes = self.queries = self.transitions = self.restarts = 0
        self.cache_bytes = self.cache_peak = 0
        self.restart_reasons = []
        self.actual_build_count = self.frontend_launch_count = 0

    def check(self):
        check_cancelled()
        if time.monotonic() >= self.deadline:
            raise BudgetExceeded("timeout_sec")

    @property
    def remaining(self):
        self.check()
        return self.deadline - time.monotonic()

    async def run(self, fn):
        self.check()
        # Only our own deadline is budget exhaustion. An explicit timeout
        # reported by a backend/identity operation must retain its typed
        # failure boundary, rather than preserving a partial graph or falling
        # through to another backend.
        with anyio.move_on_after(self.remaining) as scope:
            result = await fn()
        if scope.cancel_called:
            raise BudgetExceeded("timeout_sec")
        self.check()
        return result

    def consume(self, stream):
        self.check()
        self.transitions += len(stream.transitions)
        if self.transitions > DIVERGENCE_MAX_TRANSITIONS:
            raise BudgetExceeded("max_transitions")
        # Conservative retained Python-object estimate, not just packed payload.
        size = sys.getsizeof(stream.transitions)
        for index, event in enumerate(stream.transitions):
            if index % 1024 == 0:
                self.check()
            value = event.get("value")
            size += (
                sys.getsizeof(event)
                + sys.getsizeof(value)
                + sys.getsizeof(event.get("time_ps"))
            )
            if isinstance(value, dict):
                size += sum(sys.getsizeof(v) for v in value.values())
        # A cache capacity is an optimization limit, not an analysis limit.
        # Misses/oversized windows still run with the same coverage semantics.
        self.cache_peak = max(self.cache_peak, self.cache_bytes + size)

    def consume_page(self, page):
        from .event_pages import page_records
        self.check()
        count = len(page_records(page))
        self.transitions += count
        if self.transitions > DIVERGENCE_MAX_TRANSITIONS:
            raise BudgetExceeded('max_transitions')
        self.cache_peak = max(self.cache_peak, self.cache_bytes + page.output_bytes +
                              256 * count)

    def node(self):
        self.check()
        if self.nodes >= self.limits["max_nodes"]:
            raise BudgetExceeded("max_nodes")
        self.nodes += 1

    def restart(self, reason):
        self.check()
        if self.restarts >= DIVERGENCE_MAX_RESTARTS:
            raise BudgetExceeded("max_restarts")
        self.restarts += 1
        self.restart_reasons.append(reason)

    def record_preparation(self, metrics):
        self.actual_build_count += metrics.actual_build_count
        self.frontend_launch_count += metrics.frontend_launch_count or 0

    def metrics(self):
        return dict(
            **(self.observations.metrics() if hasattr(self, 'observations') else {}),
            actual_build_count=self.actual_build_count, frontend_launch_count=self.frontend_launch_count,
            elapsed_ms=round((time.monotonic() - self.started) * 1000, 3),
            admitted_node_count=self.nodes,
            backend_query_count=self.queries,
            transition_count=self.transitions,
            wave_cache_peak_bytes=self.cache_peak,
            restart_count=self.restarts,
            effective_timeout_sec=self.limits["timeout_sec"],
        )
