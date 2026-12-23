import asyncio
from uuid import UUID


class ChatRunTaskRegistry:
    """Owns the in-memory mapping from a Chat Run id to its tracked asyncio.Task.

    Infrastructure only, not a domain entity: a narrow, in-memory handle
    registry mirroring TerminalProcessRegistry's shape (id -> live handle),
    scoped to Chat Run execution instead of PTY processes. Holds no
    persistence and does not survive a backend restart.
    """

    def __init__(self) -> None:
        self._tasks: dict[UUID, asyncio.Task] = {}

    def register(self, run_id: UUID, task: asyncio.Task) -> None:
        if run_id in self._tasks:
            raise RuntimeError(f"Task already registered for chat run: {run_id}")
        self._tasks[run_id] = task
        task.add_done_callback(lambda _: self._tasks.pop(run_id, None))

    def get(self, run_id: UUID) -> asyncio.Task | None:
        return self._tasks.get(run_id)
