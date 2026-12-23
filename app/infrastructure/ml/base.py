from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor

from app.application.ports import ModelInfo, ModelPrediction


class ModelBusyError(RuntimeError):
    pass


class ThreadedModel(ABC):
    """Runs CPU-bound inference in a small thread pool of its own, away from the event loop.

    A timed-out caller stops waiting, but its thread cannot be stopped. New calls are therefore refused while all
    threads are busy, so a slow model cannot build up an endless queue.
    """

    def __init__(self, info: ModelInfo, max_concurrency: int) -> None:
        self._info = info
        self._max = max_concurrency
        self._running = 0
        self._pool = ThreadPoolExecutor(max_concurrency, thread_name_prefix="ml")

    @property
    def info(self) -> ModelInfo:
        return self._info

    async def predict(self, features: Mapping[str, float]) -> ModelPrediction:
        if self._running >= self._max:
            raise ModelBusyError("all inference threads are busy")
        self._running += 1
        future = asyncio.get_running_loop().run_in_executor(self._pool, self._predict, dict(features))
        future.add_done_callback(self._finished)
        return await asyncio.shield(future)

    def _finished(self, future: asyncio.Future[ModelPrediction]) -> None:
        self._running -= 1
        if not future.cancelled():
            future.exception()  # mark as seen, for callers that have already timed out

    @abstractmethod
    def _predict(self, features: dict[str, float]) -> ModelPrediction: ...
