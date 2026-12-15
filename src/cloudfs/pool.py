"""A small thread pool of daemon threads, for the session's AWS reads.

concurrent.futures.ThreadPoolExecutor joins its threads when the interpreter
exits, so a session ending with look-ahead calls in flight would wait for them.
Here nothing waits: `shutdown()` drops queued work and returns at once, and the
threads are daemons. A dropped pool (a session never closed) stops its threads
too. Work items return standard `concurrent.futures.Future`s.
"""

from __future__ import annotations

import queue
import threading
import weakref
from collections.abc import Callable
from concurrent.futures import Future
from typing import Any


def _work(q: queue.SimpleQueue, marker: threading.local) -> None:
    marker.active = True
    while True:
        item = q.get()
        if item is None:
            return
        fut, fn, args = item
        del item
        if fut.set_running_or_notify_cancel():  # else cancelled while queued
            try:
                fut.set_result(fn(*args))
            except BaseException as exc:  # noqa: BLE001 - handed to whoever waits on the future
                fut.set_exception(exc)
        # An idle thread holds nothing: a work item's function would keep its
        # session (and through it this pool) alive.
        del fut, fn, args


def _stop(q: queue.SimpleQueue, n: int) -> None:
    for _ in range(n):
        q.put(None)


class Pool:
    """Up to `size` daemon threads named `<name>_<i>`, started as work arrives.
    `marker.active` is set in each of them (to tell a worker from its caller)."""

    def __init__(self, size: int, name: str, marker: threading.local):
        self.size = size
        self.name = name
        self._marker = marker
        self._q: queue.SimpleQueue = queue.SimpleQueue()
        self._threads: list[threading.Thread] = []
        self._lock = threading.Lock()
        self._closed = False
        # The threads hold the queue, not the pool: once the pool is dropped,
        # this tells them to stop.
        self._finalizer = weakref.finalize(self, _stop, self._q, size)

    @property
    def threads(self) -> list[threading.Thread]:
        return list(self._threads)

    def submit(self, fn: Callable[..., Any], *args: Any) -> Future:
        fut: Future = Future()
        with self._lock:
            if self._closed:
                raise RuntimeError("the pool is shut down")
            self._q.put((fut, fn, args))
            if len(self._threads) < self.size:
                t = threading.Thread(target=_work, args=(self._q, self._marker),
                                     name=f"{self.name}_{len(self._threads)}", daemon=True)
                self._threads.append(t)
                t.start()
        return fut

    def shutdown(self) -> None:
        """Cancel what is queued and let the threads end after their current
        item. Does not wait for them."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
        while True:
            try:
                item = self._q.get_nowait()
            except queue.Empty:
                break
            if item is not None:
                item[0].cancel()
        self._finalizer()  # one stop per thread
