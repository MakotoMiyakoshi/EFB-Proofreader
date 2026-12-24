"""Worker processes. PyMuPDF and OpenCV run only here: a crash there must not take the record of decisions down."""

from __future__ import annotations

import multiprocessing as mp
import os
import threading
import time
from concurrent.futures import Future, ProcessPoolExecutor, as_completed
from concurrent.futures.process import BrokenProcessPool
from typing import Any, Callable, Iterable


def _init() -> None:
    os.environ["OMP_NUM_THREADS"] = "1"
    import signal
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        import cv2
        cv2.setNumThreads(1)
    except Exception:  # noqa: BLE001 - rendering works without OpenCV
        pass


def _call(name: str, args: tuple) -> Any:
    from . import tasks
    return getattr(tasks, name)(*args)


class WorkerCrash(RuntimeError):
    """The same task ended its process twice."""


class Pool:
    """A process pool that is rebuilt after a crash; the interrupted task is tried once more."""

    def __init__(self, size: int):
        self.size = size
        self._lock = threading.Lock()
        self._pool: ProcessPoolExecutor | None = None
        self._generation = 0
        self.crashes = 0

    def _get(self) -> tuple[ProcessPoolExecutor, int]:
        with self._lock:
            if self._pool is None:
                self._pool = ProcessPoolExecutor(self.size, mp_context=mp.get_context("spawn"), initializer=_init)
            return self._pool, self._generation

    def _broken(self, generation: int) -> None:
        with self._lock:
            if generation == self._generation and self._pool is not None:
                self._pool.shutdown(wait=False, cancel_futures=True)
                self._pool, self._generation, self.crashes = None, generation + 1, self.crashes + 1

    def submit(self, name: str, *args: Any) -> tuple[Future, int]:
        for _ in range(3):
            pool, generation = self._get()
            try:
                return pool.submit(_call, name, args), generation
            except (BrokenProcessPool, RuntimeError):
                self._broken(generation)
        raise WorkerCrash(name)

    def run(self, name: str, *args: Any, timeout: float = 120) -> Any:
        for attempt in range(2):
            f, generation = self.submit(name, *args)
            try:
                return f.result(timeout=timeout)
            except BrokenProcessPool as e:
                self._broken(generation)
                if attempt:
                    raise WorkerCrash(name) from e

    def map(self, name: str, calls: Iterable[tuple], done: Callable[[tuple, Any, Exception | None], None], stop: threading.Event | None = None) -> None:
        """Run all calls; `done(args, result, error)` is called in this thread as each one ends. One bad sheet does not stop the rest."""
        pending: dict[Future, tuple[tuple, int]] = {}
        retry: list[tuple] = []
        for args in calls:
            f, g = self.submit(name, *args)
            pending[f] = (args, g)
        for f in as_completed(pending):
            args, g = pending[f]
            if stop is not None and stop.is_set():
                f.cancel()
                continue
            try:
                done(args, f.result(), None)
            except BrokenProcessPool:
                self._broken(g)
                retry.append(args)
            except Exception as e:  # noqa: BLE001
                done(args, None, e)
        for args in retry:  # one at a time, so that a second crash names the culprit
            if stop is not None and stop.is_set():
                return
            try:
                done(args, self.run(name, *args), None)
            except Exception as e:  # noqa: BLE001
                done(args, None, e)

    def close(self) -> None:
        with self._lock:
            pool, self._pool = self._pool, None
        if pool is not None:
            procs = list((getattr(pool, "_processes", None) or {}).values())
            pool.shutdown(wait=False, cancel_futures=True)
            deadline = time.monotonic() + 3
            for p in procs:
                p.join(max(0.0, deadline - time.monotonic()))
                if p.is_alive():
                    p.terminate()


class Workers:
    def __init__(self, interactive: int = 3, batch: int | None = None):
        cores = os.cpu_count() or 4
        self.fast = Pool(interactive)
        self.batch = Pool(batch or max(1, min(10, cores // 2)))

    def warm_up(self) -> None:
        for _ in range(self.fast.size):
            self.fast.submit("ping")

    def close(self) -> None:
        self.fast.close()
        self.batch.close()
