"""In-process sink for dry runs and scripted tests."""

from collections import deque
from collections.abc import Iterable
from pathlib import Path

from ..daemon.sync import DayReading, SyncOk, SyncResult


class InMemorySink:
    def __init__(
        self,
        name: str,
        *,
        config_dir: Path | None = None,
        results: Iterable[SyncResult] = (),
    ):
        self.name = name
        self.pushes: list[DayReading] = []
        self._results = deque(results)

    async def push(self, reading: DayReading) -> SyncResult:
        self.pushes.append(reading)
        return self._results.popleft() if self._results else SyncOk()
