"""Host-wide execution admission shared by Build and the Instrument Tools
(docs/decisions/agent-driven-project-build-execution-adr.md §6.12: "общий с
Build Executor Runner учёт хоста", occupied means an immediate refusal, never a
queue; Build Infrastructure ADR §6.17 concurrency = 1).

Every workload that starts an isolated container on this host -- a Build Step
or Build finalization (`build_executor_runner.py`) and an Instrument Tool run
(`isolated_tool_runner.py`) -- must hold ONE lease from ONE admission object
for as long as it runs. There are not two flags checked one after the other:
the capacity check and the claim happen together under a single lock in
`try_acquire()`, so two contenders (Build vs Tool, Tool vs Tool, Build vs
Build; event-loop tasks or threads) can never both be admitted beyond the
capacity.

The module deliberately imports nothing from the runners, so both can depend
on it without a cycle. It knows only "holder kind" labels for the refusal
message; it has no notion of Build or Tool semantics.
"""

from __future__ import annotations

import threading
from typing import Literal

HolderKind = Literal["build", "tool"]

# ADR §6.12: the number of concurrent isolated workloads is configuration,
# default 1. It is host-wide, not per workload type.
DEFAULT_HOST_EXECUTION_CAPACITY = 1


class HostExecutionLease:
    """Proof of one admitted claim. Released exactly once; releasing again is
    a no-op, so an error path that releases twice can never free a slot that
    belongs to someone else."""

    __slots__ = ("kind", "_admission", "_released")

    def __init__(self, kind: HolderKind, admission: "HostExecutionAdmission") -> None:
        self.kind = kind
        self._admission = admission
        self._released = False

    def release(self) -> None:
        self._admission._release(self)


class HostExecutionAdmission:
    def __init__(self, capacity: int = DEFAULT_HOST_EXECUTION_CAPACITY) -> None:
        if capacity < 1:
            raise ValueError("capacity must be at least 1")
        self._capacity = capacity
        self._lock = threading.Lock()
        self._leases: list[HostExecutionLease] = []

    def try_acquire(self, kind: HolderKind) -> HostExecutionLease | None:
        """Atomically claims a slot. Returns the lease, or `None` when the
        host is at capacity (the caller refuses immediately; nothing waits)."""
        with self._lock:
            if len(self._leases) >= self._capacity:
                return None
            lease = HostExecutionLease(kind, self)
            self._leases.append(lease)
            return lease

    def _release(self, lease: HostExecutionLease) -> None:
        with self._lock:
            if lease._released:
                return
            lease._released = True
            self._leases.remove(lease)

    def holders(self) -> tuple[HolderKind, ...]:
        """Kinds currently holding a slot -- for refusal messages and tests."""
        with self._lock:
            return tuple(lease.kind for lease in self._leases)


# The one admission object of this backend process.
HOST_EXECUTION_ADMISSION = HostExecutionAdmission()
